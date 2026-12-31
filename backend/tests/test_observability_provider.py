"""Centralized logging goes through a BAL LogSinkProvider selected by the installation's log_sink backend."""

import logging
from unittest.mock import MagicMock, patch

import pytest

from app.adapters.models import LogSinkFailure, LogSinkUnavailable
from app.adapters.observability import create_log_sink_provider
from app.adapters.observability.base import LogSinkProvider
from app.adapters.observability.gcp import GcpLogSinkProvider
from app.exceptions import ValidationError

CONFIG = {"gcp_project_id": "proj"}


def test_factory_returns_gcp_provider_by_default():
    provider = create_log_sink_provider()
    assert isinstance(provider, GcpLogSinkProvider)
    assert isinstance(provider, LogSinkProvider)


def test_unknown_log_sink_backend_raises():
    with pytest.raises(ValidationError):
        create_log_sink_provider("loki")


@pytest.mark.asyncio
async def test_build_handler_returns_cloud_handler():
    mock_client = MagicMock()
    mock_handler = MagicMock(spec=logging.Handler)
    mock_handler.level = logging.NOTSET
    mock_client.get_default_handler.return_value = mock_handler

    with (
        patch("app.adapters.observability.gcp.cloud_logging") as mod,
        patch("app.adapters.credentials.credential_injector.load_gcp_credentials", return_value="creds"),
    ):
        mod.Client.return_value = mock_client
        handler = await create_log_sink_provider().build_handler(CONFIG, debug=False)

    assert (
        handler.sdk is mock_handler
    )  # owner-approved change (review round 2, finding 9): the provider returns the SDK handler under the one contract
    mod.Client.assert_called_once_with(project="proj", credentials="creds")


@pytest.mark.asyncio
async def test_build_handler_reports_a_missing_sdk():
    with patch("app.adapters.observability.gcp.cloud_logging", None):
        with pytest.raises(LogSinkUnavailable) as caught:
            await create_log_sink_provider().build_handler(CONFIG)
    assert caught.value.category is LogSinkFailure.CLIENT


@pytest.mark.asyncio
async def test_build_handler_reports_a_client_error():
    with (
        patch("app.adapters.observability.gcp.cloud_logging") as mod,
        patch("app.adapters.credentials.credential_injector.load_gcp_credentials", return_value=None),
    ):
        mod.Client.side_effect = Exception("bad creds")
        with pytest.raises(LogSinkUnavailable) as caught:
            await create_log_sink_provider().build_handler(CONFIG)
    assert caught.value.category is LogSinkFailure.CLIENT
