"""The retained diagnostic keys a Nextflow Job writes and every reader looks up.

The launch, the log capture, the run page reads and File registration must agree on the exact
RAW keys, for old and new Jobs alike, so the keys come from one pure builder.
"""

import pytest

from app.platform.run_diagnostics_layout import (
    pipeline_log_key,
    raw_bucket_from_config,
    report_key,
    trace_key,
)


@pytest.mark.parametrize(
    "job",
    [
        "bioaf-pipeline-12-1765700000",  # current names: run id + epoch second
        "bioaf-pipeline-12",  # historical names had no suffix
    ],
)
def test_keys_are_the_ones_jobs_have_always_written(job):
    assert pipeline_log_key(job) == f"nextflow-traces/{job}/pipeline.log"
    assert report_key(job) == f"nextflow-reports/{job}/report.html"
    assert trace_key(job) == f"nextflow-traces/{job}/trace.tsv"


@pytest.mark.parametrize(
    "job",
    ["", "../x", "a/b", "Bioaf-pipeline-1", "-rf", "bioaf pipeline", None, "a" * 254],
)
def test_a_job_name_that_is_not_a_kubernetes_name_has_no_key(job):
    for build in (pipeline_log_key, report_key, trace_key):
        with pytest.raises(ValueError):
            build(job)


@pytest.mark.parametrize(
    "cfg,expected",
    [
        ({"raw_bucket_name": "bioaf-raw-x"}, "bioaf-raw-x"),
        ({"raw_bucket_name": "  bioaf-raw-x  "}, "bioaf-raw-x"),
        ({"raw_bucket_name": ""}, None),
        ({"raw_bucket_name": "null"}, None),
        ({"raw_bucket_name": None}, None),
        ({}, None),
        (None, None),
    ],
)
def test_missing_empty_or_literal_null_raw_is_unconfigured(cfg, expected):
    assert raw_bucket_from_config(cfg) == expected
