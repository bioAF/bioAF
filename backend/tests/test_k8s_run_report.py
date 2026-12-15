"""Tests that pipeline report reads the Nextflow HTML report from GCS.

The report endpoint uses get_job_report (which reads from GCS) rather than
get_job_logs (which reads container stdout/stderr).
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.pipeline_monitor_service import PipelineMonitorService


@pytest.fixture
def mock_session():
    session = AsyncMock()
    return session


class TestRunReport:
    @pytest.mark.asyncio
    async def test_report_uses_get_job_report(self, mock_session):
        """report_for_run should call get_job_report, not get_job_logs."""
        mock_run = MagicMock()
        mock_run.id = 11
        mock_run.compute_job_ref = "bioaf-pipeline-11"
        # The recorded identity fields a launched run carries.
        mock_run.k8s_job_name = "bioaf-pipeline-11"
        mock_run.slurm_job_id = None
        mock_run.k8s_namespace = None
        mock_run.provider_metadata = {"job_name": "bioaf-pipeline-11"}
        mock_run.custom_pipeline_version_id = None
        # A realistic database answer: no other run records this Job name, and no RAW bucket is
        # configured (so there is no saved log to check the launch against).
        empty = MagicMock()
        empty.scalar_one.return_value = 0
        empty.fetchall.return_value = []
        mock_session.execute.return_value = empty

        mock_adapter = MagicMock()
        mock_adapter.get_job_report = AsyncMock(return_value="<html>report</html>")

        with patch(
            "app.services.pipeline_monitor_service.get_compute_adapter",
            return_value=mock_adapter,
        ):
            report = await PipelineMonitorService.report_for_run(mock_session, mock_run)

        mock_adapter.get_job_report.assert_called_once_with("bioaf-pipeline-11")
        # The raw HTML from the adapter is preserved, with the iframe
        # hash-nav shim appended (see `_prepare_report_for_iframe`).
        assert report.startswith("<html>report</html>")
        assert "addEventListener('click'" in report

    @pytest.mark.asyncio
    async def test_report_returns_empty_when_no_k8s_job(self, mock_session):
        """report_for_run returns empty string when the run has no compute job."""
        mock_run = MagicMock()
        mock_run.id = 99
        mock_run.compute_job_ref = None

        report = await PipelineMonitorService.report_for_run(mock_session, mock_run)
        assert report == ""
