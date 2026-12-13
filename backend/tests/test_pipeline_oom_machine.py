"""The out-of-memory failure message names the machine the pipelines pool runs (step 06)."""

from __future__ import annotations

import pytest

from app.services.pipeline_monitor_service import PipelineMonitorService
from tests.test_stack_api import _set_config


@pytest.mark.asyncio
async def test_aws_names_the_ec2_type_the_pool_runs_not_a_seeded_gce_row(session):
    await _set_config(session, "cloud_provider", "aws")
    await _set_config(session, "compute_deployed", "true")
    await _set_config(session, "k8s_pipeline_machine_type", "n2-highmem-16")
    await session.flush()
    assert await PipelineMonitorService._get_pipeline_machine_type(session) == "r5.4xlarge"


@pytest.mark.asyncio
async def test_gcp_names_its_stored_machine(session):
    await _set_config(session, "k8s_pipeline_machine_type", "n2-highmem-32")
    await session.flush()
    assert await PipelineMonitorService._get_pipeline_machine_type(session) == "n2-highmem-32"
