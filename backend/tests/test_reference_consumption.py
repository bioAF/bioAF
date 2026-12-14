"""What a Custom Pipeline receives for its Reference Dataset variables, and how a test-owned pipeline
binds and reads them (step 08, stage 6, with controlled doubles; the image suite runs the reader).

Characterized behavior, unchanged on both clouds: the picker's value ``/data/references/<gcs_prefix>``
reaches the Job as a variable (params.json and ``PARAM_*``) and nothing else. No reference file is
staged, mounted or linked to the run. Only ``input_file_ids`` become staged Files.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.models.environment import Environment
from app.models.environment_version import EnvironmentVersion
from app.models.experiment import Experiment
from app.models.file import File
from app.models.reference_dataset import ReferenceDataset, ReferenceDatasetFile, pipeline_run_references
from app.schemas.custom_pipeline import (
    CustomPipelineCreateRequest,
    CustomPipelineLaunchRequest,
    CustomPipelineVariableDefinition,
    CustomPipelineVariableValue,
    CustomPipelineVersionCreateRequest,
)
from app.services.custom_pipeline_service import CustomPipelineService
from app.settings_contract import ComputeMode
from tests.support.reference_consumption import BindingRefused, bind, param_env, reader_script

PROVIDERS = {"gcs": (GcsStorageProvider, "gs"), "s3": (S3StorageProvider, "s3")}
REFERENCES = "bioaf-references-test"

# The two step-02 transfers, by relative name, size and MD5 (local/dec-aws/02 fixtures).
UPLOAD = {
    "tiny.fa": (30506, "d31ea72408a323c96d7edb067660495f"),
    "tiny.gtf": (9467, "d7d04301f82e72f8e254ed7c723d8665"),
    "big.bin": (104857600, "4701550dfcf31b3842f226fbdc6f2f17"),
}
ARCHIVE = {
    "kraken2/hash.k2d": (96580, "8b8598468f54a7087c203ad0190555d9"),
    "kraken2/opts.k2d": (64, "a033d00cf6759407010b21700938f543"),
    "kraken2/taxo.k2d": (1551, "094d5891cdccf2f1468088855c214b2c"),
}


async def _dataset(session, org_id, scheme, *, name, category, operation, files, status="active", bucket=REFERENCES):
    prefix = f"{category}/{name}/v1/{operation}/"
    dataset = ReferenceDataset(
        organization_id=org_id,
        name=name,
        category=category,
        scope="organization",
        version="v1",
        gcs_prefix=prefix,
        status=status,
        file_count=len(files),
    )
    session.add(dataset)
    await session.flush()
    for rel, (size, md5) in files.items():
        uri = f"{scheme}://{bucket}/{prefix}{rel}"
        session.add(
            ReferenceDatasetFile(
                reference_dataset_id=dataset.id, filename=rel, gcs_uri=uri, size_bytes=size, md5_checksum=md5
            )
        )
    await session.flush()
    await session.commit()
    return dataset


@pytest.mark.parametrize("provider", sorted(PROVIDERS))
@pytest.mark.asyncio
async def test_a_view_only_user_binds_both_transfers_from_the_detail_response(
    client, session, admin_user, comp_bio_token, provider
):
    cls, scheme = PROVIDERS[provider]
    storage = cls(mode=ComputeMode.KUBERNETES)
    org = admin_user.organization_id
    upload = await _dataset(
        session, org, scheme, name="tiny", category="genome", operation="1b2c3d4e5f60718293a4b5c6d7e8f901", files=UPLOAD
    )
    archive = await _dataset(
        session,
        org,
        scheme,
        name="kraken",
        category="index",
        operation="9a8b7c6d5e4f30211203f4e5d6c7b8a9",
        files=ARCHIVE,
    )
    bindings = {}
    for dataset in (upload, archive):
        response = await client.get(
            f"/api/references/{dataset.id}", headers={"Authorization": f"Bearer {comp_bio_token}"}
        )
        assert response.status_code == 200, response.text
        category = "genome" if dataset.id == upload.id else "index"
        bindings[dataset.id] = bind(response.json(), storage=storage, references_bucket=REFERENCES, category=category)

    # The picker value ReferencePicker builds: /data/references/<gcs_prefix>, operation included.
    assert bindings[upload.id].picker_value == "/data/references/genome/tiny/v1/1b2c3d4e5f60718293a4b5c6d7e8f901/"
    assert bindings[archive.id].picker_value == "/data/references/index/kraken/v1/9a8b7c6d5e4f30211203f4e5d6c7b8a9/"
    assert {(b.relative_name, b.size_bytes, b.md5) for b in bindings[upload.id].files} == {
        (rel, *v) for rel, v in UPLOAD.items()
    }
    assert {(b.relative_name, b.size_bytes, b.md5) for b in bindings[archive.id].files} == {
        (rel, *v) for rel, v in ARCHIVE.items()
    }


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"status": "deprecated"}, "not active"),
        ({"bucket": "bioaf-other-bucket"}, "outside"),
        ({"operation": None}, "operation"),
    ],
)
@pytest.mark.asyncio
async def test_metadata_outside_the_fixture_boundary_is_never_a_grant(
    client, session, admin_user, comp_bio_token, change, reason
):
    storage = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    kwargs = {"status": change.get("status", "active"), "bucket": change.get("bucket", REFERENCES)}
    dataset = await _dataset(
        session,
        admin_user.organization_id,
        "s3",
        name="tiny",
        category="genome",
        operation="cccccccccccccccccccccccccccccccc",
        files=UPLOAD,
        **kwargs,
    )
    if "operation" in change:
        dataset.gcs_prefix = "genome/tiny/"
        await session.commit()
    detail = (
        await client.get(f"/api/references/{dataset.id}", headers={"Authorization": f"Bearer {comp_bio_token}"})
    ).json()
    with pytest.raises(BindingRefused, match=reason):
        bind(detail, storage=storage, references_bucket=REFERENCES, category="genome")


def test_a_file_from_another_operation_of_the_same_dataset_is_refused():
    storage = GcsStorageProvider(mode=ComputeMode.KUBERNETES)
    detail = {
        "id": 1,
        "status": "active",
        "category": "genome",
        "name": "tiny",
        "version": "v1",
        "gcs_prefix": "genome/tiny/v1/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/",
        "files": [
            {"storage_uri": f"gs://{REFERENCES}/genome/tiny/v1/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb/tiny.fa", "filename": "tiny.fa",
             "size_bytes": 1, "md5_checksum": "0" * 32},
        ],
    }  # fmt: skip
    with pytest.raises(BindingRefused, match="outside"):
        bind(detail, storage=storage, references_bucket=REFERENCES, category="genome")


@pytest.mark.parametrize("provider", sorted(PROVIDERS))
def test_the_reader_copies_only_bound_objects_with_the_backends_own_command(provider):
    cls, scheme = PROVIDERS[provider]
    storage = cls(mode=ComputeMode.KUBERNETES)
    detail = {
        "id": 5,
        "status": "active",
        "category": "genome",
        "name": "tiny",
        "version": "v1",
        "gcs_prefix": "genome/tiny/v1/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/",
        "files": [
            {"storage_uri": f"{scheme}://{REFERENCES}/genome/tiny/v1/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/{rel}", "filename": rel,
             "size_bytes": size, "md5_checksum": md5}
            for rel, (size, md5) in UPLOAD.items()
        ],
    }  # fmt: skip
    binding = bind(detail, storage=storage, references_bucket=REFERENCES, category="genome")
    script = reader_script(storage, {"genome_ref": binding})
    from app.platform.shell_args import ShellExpr

    for rel in UPLOAD:
        uri = f"{scheme}://{REFERENCES}/genome/tiny/v1/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/{rel}"
        assert storage.cli_copy_in(uri, ShellExpr('"$local_file"')) in script
    import re

    named = re.findall(rf"{scheme}://[a-z0-9][\w.-]*/[^\s'\"]*", script)
    assert named and all(
        u.startswith(f"{scheme}://{REFERENCES}/genome/tiny/v1/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/") for u in named
    )
    assert '"$PARAM_GENOME_REF' not in script  # the selection is compared, never used as a location
    assert param_env("genome_ref") == "PARAM_GENOME_REF"


# -- the launch: what the Job receives ------------------------------------------------------------------------


@pytest_asyncio.fixture
async def results_bucket(session):
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('results_bucket_name', 'bioaf-results-test') "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
    )
    await session.commit()


@pytest.mark.parametrize("provider", sorted(PROVIDERS))
@pytest.mark.asyncio
async def test_reference_selections_reach_the_job_as_values_only(
    session, admin_user, results_bucket, mode_adapter_factory, provider
):
    cls, scheme = PROVIDERS[provider]
    org, user = admin_user.organization_id, admin_user.id
    upload = await _dataset(
        session, org, scheme, name="tiny", category="genome", operation="1b2c3d4e5f60718293a4b5c6d7e8f901", files=UPLOAD
    )
    archive = await _dataset(
        session,
        org,
        scheme,
        name="kraken",
        category="index",
        operation="9a8b7c6d5e4f30211203f4e5d6c7b8a9",
        files=ARCHIVE,
    )
    env = Environment(name="Ref Env", organization_id=org, created_by_user_id=user, environment_type="pipeline")
    session.add(env)
    await session.flush()
    env_version = EnvironmentVersion(
        environment_id=env.id, version_number=1, status="ready", definition_format="conda",
        definition_content="name: p\n", image_uri="registry.example/org1-env1-ref-env:v1.1", created_by_user_id=user,
    )  # fmt: skip
    exp = Experiment(organization_id=org, name="Refs", owner_user_id=user)
    session.add_all([env_version, exp])
    await session.flush()
    data_file = File(
        organization_id=org, gcs_uri=f"{scheme}://bioaf-raw-test/uploads/reads.fq", filename="reads.fq",
        file_type="fastq", experiment_id=exp.id, source_type="upload",
    )  # fmt: skip
    session.add(data_file)
    await session.flush()
    pipeline = await CustomPipelineService.create_pipeline(
        session, org, user, CustomPipelineCreateRequest(name="Reference reader")
    )
    version = await CustomPipelineService.create_version(
        session, org, user, pipeline.id,
        CustomPipelineVersionCreateRequest(
            code_source_type="inline", code_content="true", entrypoint_command="sh /code/script",
            environment_version_id=env_version.id,
            variables=[
                CustomPipelineVariableDefinition(variable_name="genome_ref", variable_type="reference", reference_category="genome"),
                CustomPipelineVariableDefinition(variable_name="kraken_db", variable_type="reference", reference_category="index"),
            ],
        ),
    )  # fmt: skip
    await session.commit()

    picks = {
        "genome_ref": f"/data/references/{upload.gcs_prefix}",
        "kraken_db": f"/data/references/{archive.gcs_prefix}",
    }
    compute = AsyncMock()
    captured = {}

    async def submit(job_spec):
        from app.adapters.compute.kubernetes import _job_submit_result_from_dict

        captured["spec"] = job_spec
        return _job_submit_result_from_dict({"job_id": "job-ref", "namespace": "bioaf-pipelines", "status": "queued"})

    compute.submit_job.side_effect = submit
    storage = mode_adapter_factory(cls, org_slug="t", mode=ComputeMode.KUBERNETES)
    storage._bucket_config = {"results_bucket_name": "bioaf-results-test"}
    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=storage),
        patch("app.services.custom_pipeline_service.get_compute_adapter", return_value=compute),
        patch("app.services.experiment_service.ExperimentService.update_status", AsyncMock()),
    ):
        run = await CustomPipelineService.launch_run(
            session, org, user,
            CustomPipelineLaunchRequest(
                version_id=version.id, experiment_id=exp.id, input_file_ids=[data_file.id],
                variables=[CustomPipelineVariableValue(variable_name=n, variable_value=v) for n, v in picks.items()],
            ),
        )  # fmt: skip

    spec = captured["spec"]
    assert run.status == "running"
    # The values, exactly, in both places the workload can read them.
    env_vars = {e.name: e.value for e in spec.extra_env}
    assert {n: env_vars[param_env(n)] for n in picks} == picks
    params_init = next(s for s in spec.extra_init_containers if s.name == "write-params")
    params = json.loads(params_init.command[2].split("printf '%s' '", 1)[1].rsplit("' > /data/params.json", 1)[0])
    assert params == picks
    # Only the ordinary File is staged; no reference object is copied, mounted or linked.
    staged = " ".join(spec.stage_commands)
    assert data_file.gcs_uri in staged
    assert REFERENCES not in staged and "/data/references" not in staged
    assert "/data/references" not in json.dumps([m.__dict__ for s in spec.extra_init_containers for m in s.mounts])
    linked = await session.scalar(
        select(func.count())
        .select_from(pipeline_run_references)
        .where(pipeline_run_references.c.pipeline_run_id == run.id)
    )
    assert linked == 0


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"category": "annotation"}, "category"),
        ({"gcs_prefix": f"genome/other/v1/{'a' * 32}/"}, "prefix"),
        ({"gcs_prefix": "genome/tiny/v2/" + "a" * 32 + "/"}, "prefix"),
        ({"gcs_prefix": "genome/tiny/v1/op-a/"}, "operation"),
    ],
    ids=["other-category", "other-name", "other-version", "not-an-operation"],
)
def test_a_dataset_must_be_the_selected_category_at_its_own_transfer_prefix(change, reason):
    storage = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    prefix = change.get("gcs_prefix", f"genome/tiny/v1/{'a' * 32}/")
    detail = {
        "id": 9, "status": "active", "category": change.get("category", "genome"), "name": "tiny", "version": "v1",
        "gcs_prefix": prefix,
        "files": [{"storage_uri": f"s3://{REFERENCES}/{prefix}tiny.fa", "filename": "tiny.fa",
                   "size_bytes": 1, "md5_checksum": "0" * 32}],
    }  # fmt: skip
    with pytest.raises(BindingRefused, match=reason):
        bind(detail, storage=storage, references_bucket=REFERENCES, category="genome")


@pytest.mark.parametrize("provider", sorted(PROVIDERS))
def test_the_reader_authenticates_like_the_jobs_own_storage_commands(provider):
    """GCS key mode mounts a key file the storage CLI must activate (guarded: a no-op without it);
    S3 authenticates ambiently through IRSA."""
    from app.services.custom_pipeline_service import CustomPipelineService

    cls, scheme = PROVIDERS[provider]
    storage = cls(mode=ComputeMode.KUBERNETES)
    prefix = f"genome/tiny/v1/{'a' * 32}/"
    detail = {
        "id": 5, "status": "active", "category": "genome", "name": "tiny", "version": "v1", "gcs_prefix": prefix,
        "files": [{"storage_uri": f"{scheme}://{REFERENCES}/{prefix}tiny.fa", "filename": "tiny.fa",
                   "size_bytes": 1, "md5_checksum": "0" * 32}],
    }  # fmt: skip
    script = reader_script(
        storage, {"genome_ref": bind(detail, storage=storage, references_bucket=REFERENCES, category="genome")}
    )
    auth = CustomPipelineService._optional_auth(storage, "/secrets/gcp/key.json")
    if provider == "gcs":
        assert auth and auth in script and script.index(auth) < script.index("tiny.fa")
    else:
        assert auth == "" and "activate-service-account" not in script
