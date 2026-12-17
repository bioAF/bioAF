"""Nextflow task sizing from the resolved pipeline pool (step 06).

The service resolves the configured pool's shape per provider and hands the adapter its capacity on
the job spec; the adapter turns it into resourceLimits, the ephemeral-storage request and the STAR
sort cap. GCP's output is unchanged; an EC2 shape is sized as itself, and an unresolvable one never
inherits the GCE (14 CPU, 110 GB) fallback.
"""

from __future__ import annotations

import json

import pytest

from app.adapters.compute.kubernetes import KubernetesComputeProvider as K8s
from app.adapters.job_specs import PipelinePoolCapacity
from app.services import cluster_settings as cs
from tests.test_stack_api import _set_config


def _config(**kwargs) -> str:
    return K8s._build_nextflow_k8s_config("bioaf-pipelines", False, None, **kwargs)


def _line(config: str, prefix: str) -> str | None:
    return next((line for line in config.splitlines() if line.startswith(prefix)), None)


@pytest.mark.parametrize(
    "machine,disk",
    [("n2-highmem-16", 100), ("n2-highmem-8", 500), ("e2-standard-8", 200), ("c2-standard-60", 100)],
)
def test_gcp_sizing_through_the_resolved_pool_is_unchanged(machine, disk):
    legacy = _config(pipeline_machine_type=machine, pipeline_disk_gb=disk)
    capacity = cs.resolve("gcp", {"k8s_pipeline_machine_type": machine, "k8s_pipeline_disk_size_gb": str(disk)})
    pool = cs.job_pool_capacity(capacity)
    assert _config(pipeline_machine_type=machine, pipeline_disk_gb=disk, pipeline_pool=pool) == legacy


def test_an_ec2_pool_is_sized_as_itself():
    config = _config(
        pipeline_machine_type="r5.2xlarge",
        pipeline_pool=PipelinePoolCapacity(cpus=7, memory_gb=55, disk_allocatable_gb=89),
    )
    assert _line(config, "process.resourceLimits") == "process.resourceLimits = [cpus: 7, memory: '55.GB']"
    assert _line(config, "process.disk") == 'process.disk = { "89.GB" }'
    star = _line(config, "process { withName: 'STAR_ALIGN'")
    assert star is not None and f"--limitBAMsortRAM {10 * 1024**3}" in star


def test_an_unresolvable_pool_gets_no_gce_fallback_limits():
    config = _config(
        pipeline_machine_type="x2iedn.metal",
        pipeline_pool=PipelinePoolCapacity(cpus=None, memory_gb=None, disk_allocatable_gb=89),
    )
    assert _line(config, "process.resourceLimits") is None
    assert "14" not in (_line(config, "process.resourceLimits") or "")
    assert _line(config, "process { withName: 'STAR_ALIGN'") is None
    # Retries and the disk request still apply.
    assert _line(config, "process.maxRetries") == "process.maxRetries = 3"
    assert _line(config, "process.disk") == 'process.disk = { "89.GB" }'


@pytest.mark.asyncio
async def test_the_job_capacity_follows_the_configured_aws_pool(session):
    for key, value in {
        "cloud_provider": "aws",
        "compute_deployed": "true",
        "k8s_pipeline_machine_type": "r5.2xlarge",
        "k8s_pipeline_disk_size_gb": "100",
        "aws_cluster_settings_adopted": json.dumps(["k8s_pipeline_machine_type"]),
    }.items():
        await _set_config(session, key, value)
    await session.flush()
    pool = await cs.pipeline_job_capacity(session)
    assert pool == PipelinePoolCapacity(cpus=7, memory_gb=55, disk_allocatable_gb=88)


@pytest.mark.asyncio
async def test_the_job_capacity_on_gcp_is_its_measured_sizing(session):
    await _set_config(session, "k8s_pipeline_machine_type", "n2-highmem-16")
    await _set_config(session, "k8s_pipeline_disk_size_gb", "500")
    await session.flush()
    assert await cs.pipeline_job_capacity(session) == PipelinePoolCapacity(
        cpus=14, memory_gb=110, disk_allocatable_gb=334
    )
