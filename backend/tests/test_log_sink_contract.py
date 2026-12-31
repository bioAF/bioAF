"""The direct log sink's BAL contract: one provider per installation cloud, its own settings, typed failures.

Shared decisions (whether a sink attaches, what is reported, who closes it) live in ``startup`` and
``logging_config``; providers supply only their configuration keys, credential mechanics and handler. These
cases run the same assertions through every real provider implementation, faking only the SDK boundary.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from unittest.mock import MagicMock, patch

import pytest

from app.adapters.models import LogSinkFailure, LogSinkUnavailable
from app.adapters.observability import create_log_sink_provider
from app.adapters.observability.base import LogSinkProvider
from app.adapters.observability.gcp import GcpLogSinkProvider
from app.exceptions import ValidationError
from app.platform import cloud_provider as cp

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _identity():
    cp.reset_resolved_backends()
    yield
    cp.reset_resolved_backends()


def _resolve(monkeypatch, cloud: str) -> None:
    monkeypatch.setattr(cp, "_resolved_backends", dict(cp.POLICY[cloud]))


GCP_CONFIG = {"gcp_project_id": "proj-1", "gcp_credential_source": "vm_default"}


# --- the factory ------------------------------------------------------------------------------


async def test_the_factory_resolves_the_installation_backend_once(monkeypatch):
    _resolve(monkeypatch, "gcp")
    provider = create_log_sink_provider()
    assert isinstance(provider, GcpLogSinkProvider) and isinstance(provider, LogSinkProvider)
    assert provider.backend == "gcp"


async def test_an_unknown_backend_is_refused():
    with pytest.raises(ValidationError):
        create_log_sink_provider("loki")


async def test_the_gcp_provider_requests_only_google_settings():
    keys = GcpLogSinkProvider.config_keys
    assert "gcp_project_id" in keys
    assert all(key.startswith("gcp_") for key in keys)


# --- building the GCP handler ------------------------------------------------------------------


async def test_a_configured_gcp_sink_builds_with_the_configured_credentials():
    handler = MagicMock(spec=logging.Handler)
    handler.level = logging.NOTSET
    with (
        patch("app.adapters.observability.gcp.cloud_logging") as module,
        patch("app.adapters.credentials.credential_injector.load_gcp_credentials", return_value="creds") as load,
    ):
        module.Client.return_value.get_default_handler.return_value = handler
        built = await GcpLogSinkProvider().build_handler(GCP_CONFIG, debug=True)
    assert (
        built.sdk is handler
    )  # owner-approved change (review round 2, finding 9): the provider returns the SDK handler under the one contract
    module.Client.assert_called_once_with(project="proj-1", credentials="creds")
    assert load.call_args.args[0]["gcp_project_id"] == "proj-1"
    handler.setLevel.assert_called_with(logging.DEBUG)


@pytest.mark.parametrize("project", [None, "", "null", "  "])
async def test_no_project_is_a_configuration_failure_without_any_client(project):
    with patch("app.adapters.observability.gcp.cloud_logging") as module:
        with pytest.raises(LogSinkUnavailable) as caught:
            await GcpLogSinkProvider().build_handler({"gcp_project_id": project})
    assert caught.value.category is LogSinkFailure.CONFIGURATION
    module.Client.assert_not_called()


async def test_a_failed_credential_load_never_falls_back_to_another_identity():
    marker = "credential-detail-marker-61"
    with (
        patch("app.adapters.observability.gcp.cloud_logging") as module,
        patch(
            "app.adapters.credentials.credential_injector.load_gcp_credentials",
            side_effect=ValueError(marker),
        ),
    ):
        with pytest.raises(LogSinkUnavailable) as caught:
            await GcpLogSinkProvider().build_handler(dict(GCP_CONFIG, gcp_credential_source="service_account_key"))
    assert caught.value.category is LogSinkFailure.CREDENTIALS
    assert caught.value.exception_type == "ValueError"
    assert marker not in str(caught.value)
    module.Client.assert_not_called()


async def test_a_missing_client_library_is_reported_as_such():
    with patch("app.adapters.observability.gcp.cloud_logging", None):
        with pytest.raises(LogSinkUnavailable) as caught:
            await GcpLogSinkProvider().build_handler(GCP_CONFIG)
    assert caught.value.category is LogSinkFailure.CLIENT


async def test_a_client_construction_failure_carries_its_class_only():
    with (
        patch("app.adapters.observability.gcp.cloud_logging") as module,
        patch("app.adapters.credentials.credential_injector.load_gcp_credentials", return_value=None),
    ):
        module.Client.side_effect = RuntimeError("detail-marker-12")
        with pytest.raises(LogSinkUnavailable) as caught:
            await GcpLogSinkProvider().build_handler(GCP_CONFIG)
    assert caught.value.category is LogSinkFailure.CLIENT
    assert caught.value.exception_type == "RuntimeError"
    assert "detail-marker-12" not in str(caught.value)


async def test_a_build_past_its_deadline_times_out_and_its_late_handler_is_closed(monkeypatch):
    from app.adapters.observability import base

    monkeypatch.setattr(base, "BUILD_SECONDS", 0.05)
    release = threading.Event()
    handler = MagicMock(spec=logging.Handler)
    handler.level = logging.NOTSET

    def slow(*args, **kwargs):
        release.wait(5)
        return handler

    with (
        patch("app.adapters.observability.gcp.cloud_logging") as module,
        patch("app.adapters.credentials.credential_injector.load_gcp_credentials", side_effect=slow),
    ):
        module.Client.return_value.get_default_handler.return_value = handler
        with pytest.raises(LogSinkUnavailable) as caught:
            await GcpLogSinkProvider().build_handler(GCP_CONFIG)
        assert caught.value.category is LogSinkFailure.TIMEOUT
        release.set()
        for _ in range(100):
            if handler.close.called:
                break
            await asyncio.sleep(0.01)
    handler.close.assert_called_once()
