"""A Custom Pipeline launch, from the request to the Job the cluster receives, on GKE+GCS and EKS+S3.

The real launcher, the real storage adapter and the real Kubernetes compute adapter, with fake
Kubernetes clients. The same launch request must give the same run decisions on both clouds; what
differs is only the provider mechanics: the staging image and CLI, the cloud identity, and on GKE
key mode the Google key.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.pod_identity.aws import EksIrsaPodIdentityProvider
from app.adapters.pod_identity.gcp import GkePodIdentityProvider
from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.models.environment import Environment
from app.models.environment_version import EnvironmentVersion
from app.models.experiment import Experiment
from app.models.file import File
from app.schemas.custom_pipeline import (
    CustomPipelineCreateRequest,
    CustomPipelineLaunchRequest,
    CustomPipelineVersionCreateRequest,
)
from app.services.custom_pipeline_service import CustomPipelineService
from app.settings_contract import ComputeMode
from tests.support.bound_cluster import verified_connection
from tests.test_pipeline_runner_identity import (
    AWS_CONFIG,
    GCP_CONFIG,
    IRSA,
    ROLE,
    SA_KEY,
    WI,
    FakeCluster,
    _backend,
    _google_material,
)


@dataclass(frozen=True)
class Cloud:
    storage: type
    scheme: str
    config: dict
    identity: type


CLOUDS = {
    "eks": Cloud(storage=S3StorageProvider, scheme="s3", config=AWS_CONFIG, identity=EksIrsaPodIdentityProvider),
    "gke": Cloud(storage=GcsStorageProvider, scheme="gs", config=GCP_CONFIG, identity=GkePodIdentityProvider),
}
IMAGE = {"eks": "043671579834.dkr.ecr.us-west-1.amazonaws.com/bioaf-env-org1-env1-x:v1.1"}


@pytest_asyncio.fixture
async def results_bucket(session):
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('results_bucket_name', 'bioaf-results-test') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
    )
    await session.commit()


async def _setup(session, admin_user, scheme: str, image_uri: str):
    env = Environment(
        name="Submission Env",
        organization_id=admin_user.organization_id,
        created_by_user_id=admin_user.id,
        environment_type="pipeline",
    )
    session.add(env)
    await session.flush()
    env_version = EnvironmentVersion(
        environment_id=env.id,
        version_number=1,
        status="ready",
        definition_format="conda",
        definition_content="name: p\ndependencies: []\n",
        image_uri=image_uri,
        created_by_user_id=admin_user.id,
    )
    exp = Experiment(organization_id=admin_user.organization_id, name="Submit", owner_user_id=admin_user.id)
    session.add_all([env_version, exp])
    await session.flush()
    data_file = File(
        organization_id=admin_user.organization_id,
        gcs_uri=f"{scheme}://bioaf-raw-test/uploads/sample 1.fastq.gz",
        filename="sample 1.fastq.gz",
        file_type="fastq",
        experiment_id=exp.id,
        source_type="upload",
    )
    session.add(data_file)
    await session.flush()
    pipeline = await CustomPipelineService.create_pipeline(
        session, admin_user.organization_id, admin_user.id, CustomPipelineCreateRequest(name="Submission")
    )
    version = await CustomPipelineService.create_version(
        session,
        admin_user.organization_id,
        admin_user.id,
        pipeline.id,
        CustomPipelineVersionCreateRequest(
            code_source_type="inline",
            code_content="echo hi",
            entrypoint_command="sh /code/script",
            environment_version_id=env_version.id,
        ),
    )
    await session.commit()
    return version, exp, data_file


@pytest.mark.parametrize("cloud", ["gke", "eks"])
@pytest.mark.parametrize("key_mode", ["service_account_key", "vm_default"])
@pytest.mark.asyncio
async def test_the_same_launch_reaches_each_cluster_with_its_own_mechanics(
    session, admin_user, results_bucket, mode_adapter_factory, cloud, key_mode
):
    spec = CLOUDS[cloud]
    image_uri = IMAGE.get(cloud, "us-central1-docker.pkg.dev/bioaf-test/bioaf-images/org1-env1-x:v1.1")
    version, exp, data_file = await _setup(session, admin_user, spec.scheme, image_uri)

    storage = mode_adapter_factory(spec.storage, org_slug="t", mode=ComputeMode.KUBERNETES)
    storage._bucket_config = {"results_bucket_name": "bioaf-results-test", "raw_bucket_name": "bioaf-raw-test"}
    compute = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    # Owner-approved change (review round 7, finding 1): a launch needs a verified cluster instance.
    verified_connection(compute)
    compute._pod_identity_provider = spec.identity()
    compute._namespace_ready, compute._autoscaler_ready = False, True
    compute._cluster_config = dict(spec.config)
    cluster = FakeCluster(namespace_exists=False, annotations=None)

    async def fresh():
        return None

    with (
        patch("app.platform.cloud_provider.backend_for", _backend(cloud)),
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch("app.services.custom_pipeline_service.get_compute_adapter", return_value=compute),
        patch("app.services.experiment_service.ExperimentService.update_status", AsyncMock()),
        patch.object(compute, "_ensure_cluster_config_fresh", fresh),
        patch.object(compute, "_ensure_autoscaler_if_aws", AsyncMock()),
        patch.object(compute, "_read_gcp_credentials", AsyncMock(return_value=(key_mode, SA_KEY))),
        patch.object(compute, "_get_k8s_batch_client", return_value=cluster.batch),
        patch.object(compute, "_get_k8s_core_client", return_value=cluster.core),
        patch.object(compute, "_get_k8s_rbac_client", return_value=cluster.rbac),
    ):
        run = await CustomPipelineService.launch_run(
            session,
            admin_user.organization_id,
            admin_user.id,
            CustomPipelineLaunchRequest(
                version_id=version.id, experiment_id=exp.id, input_file_ids=[data_file.id], variables=[]
            ),
        )

    # The same run decisions on both clouds.
    assert run.status == "running" and run.failure_reason is None
    assert run.compute_job_ref == cluster.submitted["metadata"]["name"]

    pod = cluster.submitted["spec"]["template"]["spec"]
    inits = {c["name"]: c for c in pod["initContainers"]}
    (main,) = pod["containers"]
    assert main["image"] == image_uri  # the recorded image, as is
    stage = inits["stage-inputs"]
    assert stage["image"] == storage.staging_image()
    staged = stage["command"][2]
    assert storage.cli_copy_in(data_file.gcs_uri, "/data/submit/uploads/sample 1.fastq.gz") in staged
    assert pod["serviceAccountName"] == "bioaf-pipeline-runner"

    if cloud == "eks":
        assert cluster.annotations == {IRSA: ROLE}
        assert cluster.secrets_created == [] and cluster.secret_reads == []
        assert _google_material(cluster.submitted) == []
    else:
        assert cluster.annotations == {WI: "bioaf-pipeline-runner@bioaf-test.iam.gserviceaccount.com"}
        has_key = key_mode == "service_account_key"
        assert bool(cluster.secrets_created) is has_key
        # The guarded activation (a no-op without a key file) stays in the scripts in both modes, as before.
        mounted = [m for m in _google_material(cluster.submitted) if not m.startswith("activation")]
        assert bool(mounted) is has_key
    assert "CANARY-KEY" not in json.dumps(cluster.submitted)
