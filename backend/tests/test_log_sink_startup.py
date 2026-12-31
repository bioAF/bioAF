"""Startup attaches the direct log sink of the installation's own cloud, through the real lifespan steps.

These run the real ``bootstrap_metadata``, ``cloud_identity`` and ``cloud_logging`` steps and the real
``attach_cloud_logging``. Only the external boundaries are replaced: the CloudWatch Logs service is a loopback
receiver speaking the real wire protocol (``tests.support.cloudwatch_logs``), and Google Cloud Logging is the
recording transport behind a real ``CloudLoggingHandler`` (``tests.support.log_sinks``). Every Google client,
Application Default Credentials lookup and metadata read is forbidden on AWS, not assumed absent.
"""

from __future__ import annotations

import logging
from contextlib import AsyncExitStack, asynccontextmanager
from unittest.mock import patch

import pytest

from app import startup
from app.config import settings
from app.logging_config import get_app_logger
from app.platform import cloud_provider as cp
from app.platform.platform_config_service import PlatformConfigService
from tests.support import cloudwatch_logs, log_sinks

pytestmark = pytest.mark.asyncio

ACCOUNT = "043671579834"
REGION = "us-west-2"
APPLICATION_GROUP = f"/bioaf/{ACCOUNT}-{REGION}/application"
MARKER = "direct-sink-marker-7c1f"


def _steps_through(name: str) -> list[startup.Step]:
    names = [s.name for s in startup.NORMAL_STEPS]
    return startup.NORMAL_STEPS[: names.index(name) + 1]


@asynccontextmanager
async def _lifespan(engine):
    ctx = startup.StartupContext(engine=engine, stack=AsyncExitStack(), subscriptions=AsyncExitStack())
    async with ctx.stack:
        await ctx.stack.enter_async_context(ctx.after_work)
        yield ctx


@pytest.fixture
def metadata_unavailable(monkeypatch):
    from app.services import bootstrap_metadata as bm

    monkeypatch.setattr(bm, "_read_explicit_cloud_provider", lambda: None)
    monkeypatch.setattr(bm, "_detect_cloud_provider", lambda: None)
    monkeypatch.setattr(bm, "_read_metadata_attribute", lambda url=None: None)


@pytest.fixture
def google_forbidden(monkeypatch):
    """Any Google logging client or credential lookup fails the test."""
    calls: list[str] = []

    def forbidden(name):
        def call(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"Google call on AWS: {name}")

        return call

    monkeypatch.setattr("google.cloud.logging.Client", forbidden("google.cloud.logging.Client"))
    monkeypatch.setattr("google.auth.default", forbidden("google.auth.default"))
    monkeypatch.setattr(
        "app.adapters.credentials.credential_injector.load_gcp_credentials", forbidden("load_gcp_credentials")
    )
    return calls


@pytest.fixture(autouse=True)
def _restore_bioaf_handlers():
    bioaf = logging.getLogger("bioaf")
    before = list(bioaf.handlers)
    level = bioaf.level
    bioaf.setLevel(logging.INFO)
    yield
    for handler in list(bioaf.handlers):
        if handler not in before:
            bioaf.removeHandler(handler)
    bioaf.setLevel(level)


async def _store(session, **values):
    for key, value in values.items():
        await PlatformConfigService.set(session, key, value)
    await session.commit()


@pytest.mark.xfail(strict=True, reason="stage 3: the AWS direct sink does not exist yet (factory accepts only GCP)")
@pytest.mark.parametrize("stale_project", [False, True])
async def test_stored_aws_attaches_the_aws_sink_without_google_settings_or_calls(
    session, db_engine, monkeypatch, metadata_unavailable, google_forbidden, stale_project
):
    values = {"cloud_provider": "aws", "aws_account_id": ACCOUNT, "aws_region": REGION}
    if stale_project:
        values["gcp_project_id"] = "stale-legacy-project"
    await _store(session, **values)
    monkeypatch.setattr(settings, "log_delivery", "direct")
    with cloudwatch_logs.running(monkeypatch) as receiver:
        async with _lifespan(db_engine) as ctx:
            await startup.run_steps(_steps_through("cloud_logging"), ctx)
            assert cp.backend_for("log_sink") == "aws"
            get_app_logger("app.services.example").warning("%s", MARKER)
        # Unwinding closed the sink, so everything admitted was sent before the receiver stops.
        assert sum(MARKER in message for message in receiver.put_messages(APPLICATION_GROUP)) == 1
    assert google_forbidden == []


async def test_legacy_gcp_direct_attaches_the_google_sink(session, db_engine, monkeypatch, metadata_unavailable):
    """The successful GCP control: a legacy installation (no cloud row) ships through the Google handler."""
    await _store(session, gcp_project_id="legacy-project")
    monkeypatch.setattr(settings, "log_delivery", "direct")
    log_sinks.reset()
    handler = log_sinks.real_handler()
    with patch("app.adapters.observability.gcp.cloud_logging.Client") as client_cls:
        client_cls.return_value.get_default_handler.return_value = handler
        async with _lifespan(db_engine) as ctx:
            await startup.run_steps(_steps_through("cloud_logging"), ctx)
            get_app_logger("app.services.example").warning("%s", MARKER)
            assert client_cls.call_args.kwargs.get("project") == "legacy-project"
    assert [entry for entry in log_sinks.RecordingTransport.sent if MARKER in str(entry["message"])]


async def test_stdout_delivery_does_no_sink_work(session, db_engine, monkeypatch, metadata_unavailable):
    """Default stdout: no provider, platform_config read, credential or SDK work for logging."""
    await _store(session, cloud_provider="aws", aws_account_id=ACCOUNT, aws_region=REGION)
    monkeypatch.setattr(settings, "log_delivery", "stdout")

    def forbidden(*args, **kwargs):
        raise AssertionError("sink work in stdout delivery")

    monkeypatch.setattr("app.adapters.observability.create_log_sink_provider", forbidden)
    monkeypatch.setattr("app.logging_config.attach_cloud_logging", forbidden)
    before = list(logging.getLogger("bioaf").handlers)
    async with _lifespan(db_engine) as ctx:
        await startup.run_steps(_steps_through("cloud_logging"), ctx)
        assert logging.getLogger("bioaf").handlers == before
