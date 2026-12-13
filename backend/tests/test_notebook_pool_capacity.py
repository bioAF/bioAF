"""Notebook tier availability follows the resolved interactive pool on each cloud (step 06).

GCP keeps its rule (a tier fits when strictly smaller than one node; an unreadable machine name
falls back to the default pool). On AWS the tiers are judged against the EC2 shape the pool runs;
an unresolvable one marks no tier available rather than borrowing the GCE default's capacity.
"""

from __future__ import annotations

import json

import pytest

from app.services.notebook_service import NotebookService
from tests.test_stack_api import _set_config


async def _rows(session, **rows):
    for key, value in rows.items():
        await _set_config(session, key, value)
    await session.flush()


def _available(result):
    return {p["name"] for p in result["profiles"] if p["available"]}


@pytest.mark.asyncio
async def test_aws_judges_tiers_against_the_pool_it_runs_not_a_seeded_gce_row(session):
    # Seeded n2-highmem-16 (16/128) would unlock "large"; the pool actually runs m5.2xlarge (8/32).
    await _rows(session, cloud_provider="aws", compute_deployed="true", k8s_interactive_machine_type="n2-highmem-16")
    result = await NotebookService.get_resource_profile_availability(session)
    assert result["pool_machine_type"] == "m5.2xlarge"
    assert _available(result) == {"small", "medium"}


@pytest.mark.asyncio
async def test_aws_uses_a_configured_ec2_shape(session):
    await _rows(
        session,
        cloud_provider="aws",
        compute_deployed="true",
        k8s_interactive_machine_type="r5.8xlarge",
        aws_cluster_settings_adopted=json.dumps(["k8s_interactive_machine_type"]),
    )
    result = await NotebookService.get_resource_profile_availability(session)
    assert result["pool_machine_type"] == "r5.8xlarge"
    assert _available(result) == {"small", "medium", "large", "xlarge", "2xlarge"}


@pytest.mark.asyncio
async def test_aws_never_borrows_gce_capacity_for_an_unresolvable_shape(session):
    await _rows(
        session,
        cloud_provider="aws",
        compute_deployed="true",
        k8s_interactive_machine_type="x2iedn.metal",
        aws_cluster_settings_adopted=json.dumps(["k8s_interactive_machine_type"]),
    )
    result = await NotebookService.get_resource_profile_availability(session)
    assert result["pool_machine_type"] == "x2iedn.metal"
    assert _available(result) == set()


@pytest.mark.asyncio
async def test_gcp_still_falls_back_to_the_default_pool_for_an_unreadable_name(session):
    await _rows(session, k8s_interactive_machine_type="custom-weird")
    result = await NotebookService.get_resource_profile_availability(session)
    assert result["pool_machine_type"] == "custom-weird"
    assert _available(result) == {"small", "medium"}
