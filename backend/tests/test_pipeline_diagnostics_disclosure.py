"""Credentials stay out of the head pod's output and out of the diagnostics bioAF generates.

The head pod prints its generated Nextflow config before running, so that config reaches the pod log,
the saved log and failure excerpts. It names the credential Secret and mount path, never a credential
value, even when credentials are configured. bioAF's own diagnostic records about retained reads,
saves and captures carry the error class only: a provider's message can carry a signed URL or a key.
Workload text itself is preserved as written (the stage 2 compatibility check found no application
secret reaching it, so no filter rewrites it).
"""

from __future__ import annotations

import logging

import pytest

from app.adapters.compute.kubernetes import KubernetesComputeProvider
from app.adapters.job_specs import NextflowJobSpec
from app.adapters.storage.retained_text import read_retained_text, save_retained_text
from app.settings_contract import ComputeMode

MARKER_KEY = "SYNTHETIC-PRIVATE-KEY-6f1c"
MARKER_URL = "https://storage.example/o?X-Goog-Signature=SYNTHETIC-SIG-9a2b"


def _spec() -> NextflowJobSpec:
    return NextflowJobSpec(
        run_id=12,
        pipeline_key="nf-core/rnaseq",
        pipeline_source="nf-core/rnaseq",
        pipeline_version="3.14.0",
        parameters={"genome": "GRCh38"},
        sample_sheet="sample\n",
        experiment_id=4,
    )


@pytest.mark.parametrize("has_gcs_secret", [True, False])
def test_the_printed_nextflow_config_carries_no_credential_value(mode_adapter_factory, has_gcs_secret):
    adapter = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    adapter._cluster_config = {
        "raw_bucket_name": "bioaf-raw-x",
        "results_bucket_name": "bioaf-results-x",
        "gcp_service_account_key": f'{{"private_key": "{MARKER_KEY}"}}',
        "pipeline_runner_role_arn": "arn:aws:iam::123456789012:role/runner",
    }
    from app.adapters.storage.gcs import GcsStorageProvider

    launch = adapter._resolve_nextflow_launch(
        _spec(), "bioaf-pipeline-12-1765700000", has_gcs_secret, False, GcsStorageProvider()
    )
    printed = launch.config + "\n" + " ".join(launch.command)
    assert MARKER_KEY not in printed
    if has_gcs_secret:
        assert "/secrets/gcp/key.json" in launch.config  # a path, not the key


class _Leaky:
    """A storage adapter whose every failure message carries a signed URL."""

    def build_uri(self, bucket, key):
        return f"gs://{bucket}/{key}"

    async def read_current(self, uri, *, max_bytes):
        raise ConnectionError(f"reset while reading {MARKER_URL}")

    async def write_bytes_create_only(self, uri, data, *, content_type="application/octet-stream"):
        raise ConnectionError(f"lost reply from {MARKER_URL}")


@pytest.mark.asyncio
async def test_retained_read_and_save_records_carry_no_provider_message(caplog):
    caplog.set_level(logging.DEBUG)
    await read_retained_text(_Leaky(), "gs://b/nextflow-traces/j/pipeline.log")
    await save_retained_text(_Leaky(), "gs://b/nextflow-traces/j/pipeline.log", b"log")
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "error_type=ConnectionError" in text
    assert MARKER_URL not in text and "SYNTHETIC-SIG" not in text


def test_workload_text_is_preserved_as_written():
    """A log line that merely looks like a credential is the scientist's own text and is kept."""
    from app.services.pipeline_monitor_service import PipelineMonitorService

    log = "sample token=AAAA-not-a-secret\nERROR ~ Error executing process > 'STAR (s1)'\nexit 1\n"
    assert PipelineMonitorService._failure_excerpt(log) == "ERROR ~ Error executing process > 'STAR (s1)'\nexit 1\n"
