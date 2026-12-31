"""Tests for Google Cloud Logging configuration.

Verifies that configure_logging sets up stdout, that attach_cloud_logging
adds a Cloud Logging handler when credentials are provided, and that
failures fall back gracefully.
"""

import logging

import pytest
from unittest.mock import MagicMock, patch


class TestGceDetection:
    """Test GCE metadata server detection."""

    def test_detects_gce_when_metadata_responds(self):
        from app.logging_config import is_running_on_gce

        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.read.return_value = b"test-project"
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch("app.logging_config.urllib.request.urlopen", return_value=mock_response):
            assert is_running_on_gce() is True

    def test_not_gce_when_metadata_unavailable(self):
        from app.logging_config import is_running_on_gce

        with patch(
            "app.logging_config.urllib.request.urlopen",
            side_effect=Exception("Connection refused"),
        ):
            assert is_running_on_gce() is False


class TestGetGceProjectId:
    """Test GCE project ID retrieval from metadata."""

    def test_returns_project_id(self):
        from app.logging_config import get_gce_project_id

        mock_response = MagicMock()
        mock_response.read.return_value = b"my-gcp-project"
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch("app.logging_config.urllib.request.urlopen", return_value=mock_response):
            assert get_gce_project_id() == "my-gcp-project"

    def test_strips_whitespace(self):
        from app.logging_config import get_gce_project_id

        mock_response = MagicMock()
        mock_response.read.return_value = b"  my-project \n"
        mock_response.__enter__ = lambda s: s
        mock_response.__exit__ = MagicMock(return_value=False)

        with patch("app.logging_config.urllib.request.urlopen", return_value=mock_response):
            assert get_gce_project_id() == "my-project"


class TestConfigureLogging:
    """Test configure_logging (stdout only)."""

    def setup_method(self):
        logging.getLogger("bioaf").handlers.clear()

    def test_stdout_handler_always_present(self):
        from app.logging_config import configure_logging

        configure_logging(debug=False)

        bioaf_logger = logging.getLogger("bioaf")
        stream_handlers = [h for h in bioaf_logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) >= 1

    def test_no_cloud_handler_from_configure(self):
        from app.logging_config import configure_logging

        configure_logging(debug=False)

        bioaf_logger = logging.getLogger("bioaf")
        handler_types = [type(h).__name__ for h in bioaf_logger.handlers]
        assert "CloudLoggingHandler" not in handler_types

    def test_debug_mode_sets_debug_level(self):
        from app.logging_config import configure_logging

        configure_logging(debug=True)
        assert logging.getLogger("bioaf").level == logging.DEBUG

    def test_production_mode_sets_info_level(self):
        from app.logging_config import configure_logging

        configure_logging(debug=False)
        assert logging.getLogger("bioaf").level == logging.INFO


class TestAttachCloudLogging:
    """attach_cloud_logging admits the handler the provider built with the configured credentials."""

    def setup_method(self):
        logging.getLogger("bioaf").handlers.clear()

    def _build(self, credentials):
        import asyncio

        from app.adapters.observability.gcp import GcpLogSinkProvider

        with patch("app.adapters.credentials.credential_injector.load_gcp_credentials", return_value=credentials):
            return asyncio.run(GcpLogSinkProvider().build_handler({"gcp_project_id": "test-project"}))

    def test_attaches_handler_with_credentials(self):
        from app.logging_config import attach_cloud_logging, configure_logging

        configure_logging(debug=False)

        mock_client = MagicMock()
        mock_handler = MagicMock(spec=logging.Handler)
        mock_handler.level = logging.NOTSET
        mock_client.get_default_handler.return_value = mock_handler
        mock_creds = MagicMock()

        with patch("app.adapters.observability.gcp.cloud_logging") as mock_module:
            mock_module.Client.return_value = mock_client
            attach_cloud_logging(self._build(mock_creds), backend="gcp")
            mock_module.Client.assert_called_once_with(project="test-project", credentials=mock_creds)

        from tests.support import log_sinks

        bioaf_logger = logging.getLogger("bioaf")
        assert (
            mock_handler in [getattr(h, "sdk", h) for h in log_sinks.direct_handlers()]
        )  # owner-approved change (review round 2, finding 9): the provider returns the SDK handler under the one contract
        for registered in [
            h for h in bioaf_logger.handlers if getattr(getattr(h, "inner", None), "sdk", None) is mock_handler
        ]:
            bioaf_logger.removeHandler(registered)

    def test_attaches_handler_with_application_default_credentials(self):
        from app.logging_config import attach_cloud_logging, configure_logging

        configure_logging(debug=False)

        mock_client = MagicMock()
        mock_handler = MagicMock(spec=logging.Handler)
        mock_handler.level = logging.NOTSET
        mock_client.get_default_handler.return_value = mock_handler

        with patch("app.adapters.observability.gcp.cloud_logging") as mock_module:
            mock_module.Client.return_value = mock_client
            attach_cloud_logging(self._build(None), backend="gcp")
            mock_module.Client.assert_called_once_with(project="test-project", credentials=None)

        from tests.support import log_sinks

        bioaf_logger = logging.getLogger("bioaf")
        assert (
            mock_handler in [getattr(h, "sdk", h) for h in log_sinks.direct_handlers()]
        )  # owner-approved change (review round 2, finding 9): the provider returns the SDK handler under the one contract
        for registered in [
            h for h in bioaf_logger.handlers if getattr(getattr(h, "inner", None), "sdk", None) is mock_handler
        ]:
            bioaf_logger.removeHandler(registered)

    def test_a_client_error_leaves_stdout_only(self):
        from app.adapters.models import LogSinkUnavailable
        from app.logging_config import configure_logging

        configure_logging(debug=False)

        with patch("app.adapters.observability.gcp.cloud_logging") as mock_module:
            mock_module.Client.side_effect = Exception("Bad credentials")
            with pytest.raises(LogSinkUnavailable):
                self._build(MagicMock())

        bioaf_logger = logging.getLogger("bioaf")
        stream_handlers = [h for h in bioaf_logger.handlers if isinstance(h, logging.StreamHandler)]
        assert len(stream_handlers) >= 1

    def test_skipped_when_library_missing(self):
        from app.adapters.models import LogSinkUnavailable
        from app.logging_config import configure_logging

        configure_logging(debug=False)

        with patch("app.adapters.observability.gcp.cloud_logging", None):
            with pytest.raises(LogSinkUnavailable):
                self._build(MagicMock())

        bioaf_logger = logging.getLogger("bioaf")
        handler_types = [type(h).__name__ for h in bioaf_logger.handlers]
        assert "CloudLoggingHandler" not in handler_types
