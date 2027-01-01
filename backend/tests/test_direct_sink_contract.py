"""One typed delivery contract and one build deadline for the direct sink (review round 2, finding 9).

Both providers return a ``DirectLogHandler`` whose ``deliver`` reports a ``DeliveryResult`` (in
``app.adapters.models``); shared delivery calls only that, with no branch on the handler's type and no error channel
of its own. Credentials and construction share one deadline. A build that times out or whose caller is cancelled
yields no handler to anyone, and a handler it produces afterwards is closed exactly once.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from app import logging_config
from app.adapters.models import LogSinkFailure, LogSinkUnavailable
from app.adapters.observability import base
from app.adapters.observability.aws import AwsLogSinkProvider
from app.adapters.observability.gcp import GcpLogSinkProvider
from tests.support import log_sinks

pytestmark = pytest.mark.asyncio

GCP_CONFIG = {"gcp_project_id": "proj-1", "gcp_credential_source": "vm_default"}
AWS_CONFIG = {"aws_account_id": "123456789012", "aws_region": "us-west-1"}


def _record(message: str = "hello") -> logging.LogRecord:
    return logging.LogRecord("bioaf.test", logging.INFO, __file__, 1, message, None, None)


# --- one contract -----------------------------------------------------------------------------------------------


async def test_delivery_result_is_a_bal_model():
    from app.adapters.models import DeliveryResult

    assert DeliveryResult.__module__ == "app.adapters.models"
    assert not hasattr(base, "DeliveryResult") or base.DeliveryResult is DeliveryResult


async def test_shared_delivery_has_no_handler_type_branch_or_error_channel():
    source = inspect.getsource(logging_config)
    assert "isinstance(inner, DirectLogHandler)" not in source
    assert "handleError" not in source.split("def attach_cloud_logging", 1)[1].split("\ndef ", 1)[0]
    assert "failed = threading.local()" not in source


async def test_the_gcp_provider_returns_a_direct_handler_over_the_sdk_handler():
    sdk = log_sinks.real_sdk_handler()
    with (
        patch("app.adapters.observability.gcp.cloud_logging") as module,
        patch("app.adapters.credentials.credential_injector.load_gcp_credentials", return_value="creds"),
    ):
        module.Client.return_value.get_default_handler.return_value = sdk
        built = await GcpLogSinkProvider().build_handler(GCP_CONFIG)
    assert isinstance(built, base.DirectLogHandler)
    log_sinks.reset()
    assert built.deliver(_record("one")).accepted
    assert [s["message"] for s in log_sinks.RecordingTransport.sent] == ["one"]


async def test_the_gcp_handler_reports_a_failed_send_as_its_result():
    sdk = log_sinks.real_sdk_handler()
    from app.adapters.observability.gcp import CloudLoggingDelivery

    handler = CloudLoggingDelivery(sdk)
    log_sinks.reset()
    log_sinks.RecordingTransport.fail_send = True
    result = handler.deliver(_record())
    assert (result.accepted, result.failure) == (False, "unreachable")


async def test_the_gcp_handler_reports_a_rejection():
    from google.api_core import exceptions as gexc

    from app.adapters.observability.gcp import CloudLoggingDelivery

    sdk = MagicMock(spec=logging.Handler)
    sdk.level = logging.INFO
    sdk.handle.side_effect = gexc.InvalidArgument("bad entry")
    result = CloudLoggingDelivery(sdk).deliver(_record())
    assert (result.accepted, result.failure) == (False, "rejected")


async def test_the_gcp_handler_closes_its_sdk_handler_once():
    from app.adapters.observability.gcp import CloudLoggingDelivery

    sdk = MagicMock(spec=logging.Handler)
    sdk.level = logging.INFO
    handler = CloudLoggingDelivery(sdk)
    handler.close()
    handler.close()
    sdk.close.assert_called_once()


# --- one deadline -------------------------------------------------------------------------------------------------


async def test_aws_credential_acquisition_counts_against_the_build_deadline(monkeypatch):
    monkeypatch.setattr(base, "BUILD_SECONDS", 0.02)
    built = []

    async def slow_acquire(self, config):
        await asyncio.sleep(0.08)
        return MagicMock(session=MagicMock())

    def client(self, *args, **kwargs):
        built.append(1)
        return MagicMock()

    with (
        patch("app.adapters.credentials.aws.AwsCredentialsProvider.acquire", slow_acquire),
        patch("app.adapters.credentials.aws.AwsCredentialsProvider.client", client),
    ):
        started = time.monotonic()
        with pytest.raises(LogSinkUnavailable) as caught:
            await AwsLogSinkProvider().build_handler(AWS_CONFIG)
        elapsed = time.monotonic() - started
    assert caught.value.category is LogSinkFailure.TIMEOUT
    assert elapsed < 0.07
    await asyncio.sleep(0.1)
    assert built == []  # no handler is constructed after the deadline


async def test_gcp_credential_loading_counts_against_the_build_deadline(monkeypatch):
    monkeypatch.setattr(base, "BUILD_SECONDS", 0.02)
    sdk = MagicMock(spec=logging.Handler)
    sdk.level = logging.INFO

    def slow(*args, **kwargs):
        time.sleep(0.08)
        return "creds"

    with (
        patch("app.adapters.observability.gcp.cloud_logging") as module,
        patch("app.adapters.credentials.credential_injector.load_gcp_credentials", side_effect=slow),
    ):
        module.Client.return_value.get_default_handler.return_value = sdk
        with pytest.raises(LogSinkUnavailable) as caught:
            await GcpLogSinkProvider().build_handler(GCP_CONFIG)
        assert caught.value.category is LogSinkFailure.TIMEOUT
        for _ in range(50):
            if sdk.close.called:
                break
            await asyncio.sleep(0.01)
    sdk.close.assert_called_once()


# --- cancellation -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["gcp", "aws"])
async def test_a_cancelled_build_closes_its_late_handler_exactly_once(provider):
    release = threading.Event()
    entered = threading.Event()
    closed = []

    class Probe(base.DirectLogHandler):
        def deliver(self, record):
            raise AssertionError("never delivered")

        def close(self):
            closed.append(1)
            super().close()

    def blocked(*_args, **_kwargs):
        entered.set()
        release.wait(5)
        return MagicMock()

    if provider == "gcp":
        patches = (
            patch("app.adapters.observability.gcp.cloud_logging"),
            patch("app.adapters.credentials.credential_injector.load_gcp_credentials", side_effect=blocked),
            patch("app.adapters.observability.gcp.CloudLoggingDelivery", lambda sdk: Probe()),
        )
        build = GcpLogSinkProvider().build_handler(GCP_CONFIG)
    else:

        async def acquire(self, config):
            return MagicMock(session=MagicMock())

        def probe_handler(client, group):
            return Probe()

        patches = (
            patch("app.adapters.credentials.aws.AwsCredentialsProvider.acquire", acquire),
            patch("app.adapters.credentials.aws.AwsCredentialsProvider.client", side_effect=blocked),
            patch("app.adapters.observability.aws.CloudWatchLogsHandler", probe_handler),
        )
        build = AwsLogSinkProvider().build_handler(AWS_CONFIG)
    with patches[0], patches[1], patches[2]:
        task = asyncio.ensure_future(build)
        while not entered.is_set():
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        for _ in range(100):
            if closed:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
    assert closed == [1]


async def test_a_handler_that_arrives_before_the_caller_takes_it_is_closed_when_the_caller_is_gone():
    """The race the round 1 owner missed: the build finished, but its caller was cancelled before receiving it."""
    late = base._Late()
    probe = MagicMock(spec=logging.Handler)
    assert late.arrive(probe) is probe
    late.abandon()
    late.abandon()
    probe.close.assert_called_once()
    assert late.claim() is False
