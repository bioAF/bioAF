"""A Reference Dataset uploaded or imported through a transfer operation is consumed by its prefix,
which now ends in the operation token: a Pipeline Run's reference paths link to exactly that
dataset (and never to another version that shares the name/version part of the prefix)."""

import uuid

import pytest
from sqlalchemy import text

from app.models.pipeline_run import PipelineRun
from app.models.reference_dataset import ReferenceDataset
from app.services.pipeline_run_service import PipelineRunService


@pytest.mark.asyncio
async def test_a_transfer_operation_prefix_links_its_own_dataset(session, admin_user):
    org = admin_user.organization_id
    datasets = {}
    for label in ("aborted", "saved"):
        op = uuid.uuid4().hex
        ds = ReferenceDataset(
            organization_id=org,
            name=f"GRCh38 {label}",
            category="genome",
            scope="internal",
            version=label,
            gcs_prefix=f"genome/grch38/v45/{op}/",
            transfer_operation=op,
            status="active",
        )
        session.add(ds)
        await session.flush()
        datasets[label] = ds
    run = PipelineRun(organization_id=org, pipeline_name="nf-core/rnaseq", status="pending")
    session.add(run)
    await session.flush()

    saved = datasets["saved"]
    params = {
        "fasta": f"/data/references/{saved.gcs_prefix}genome.fa",
        "gtf": f"/data/references/{saved.gcs_prefix}idx/genes.gtf",
    }
    linked = await PipelineRunService._link_references_from_params(session, run.id, org, params)
    await session.commit()

    assert linked == [saved.id]
    rows = (
        await session.execute(
            text("SELECT reference_dataset_id FROM pipeline_run_references WHERE pipeline_run_id = :id"),
            {"id": run.id},
        )
    ).fetchall()
    assert [r[0] for r in rows] == [saved.id]
