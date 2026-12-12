"""Credential work that outlives its caller's wait stays owned until it settles (plan step 05 reliability).

A deadline bounds how long a caller waits for AWS credential acquisition or validation, but a thread cannot be
cancelled, and not every source in the standard credential chain is bounded by the metadata settings (a
``credential_process`` command, for example). So the blocking work runs as a tracked, non-cancellable task of the
bound ``TaskOwner``: shutdown sees it, and a second call while it is still running waits on the same work instead
of starting another. A failure after the caller gave up is observed with its type only.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from unittest.mock import MagicMock, patch

import pytest

from app import runtime
from app.adapters.credentials import aws as aws_credentials
from app.adapters.credentials.aws import AwsCredentialBudgets, AwsCredentialsProvider
from app.adapters.credentials.base import CredentialAcquisitionError, CredentialFailureCategory
from app.adapters.validation import aws as aws_validation

pytestmark = pytest.mark.asyncio

ACQUIRE_ROLE = "aws-credential-acquisition"
VALIDATE_ROLE = "aws-credential-validation"


class _BlockingSession:
    """A session whose credential resolution blocks until released, counting how often it was started."""

    def __init__(self, release: threading.Event, *, fail_with: BaseException | None = None):
        self.release = release
        self.fail_with = fail_with
        self.started = 0

    def get_credentials(self):
        self.started += 1
        self.release.wait(10)
        if self.fail_with is not None:
            raise self.fail_with
        credentials = MagicMock()
        credentials.method = "iam-role"
        return credentials


def _provider(session) -> AwsCredentialsProvider:
    provider = AwsCredentialsProvider(budgets=AwsCredentialBudgets(acquisition_seconds=0.1))
    provider.session = lambda region=None: session  # type: ignore[method-assign]
    return provider


async def _settle(release: threading.Event) -> None:
    release.set()
    for _ in range(200):
        if aws_credentials.acquisitions.in_flight() == 0 and aws_validation.validations.in_flight() == 0:
            return
        await asyncio.sleep(0.01)


async def test_timed_out_acquisition_stays_owned_until_it_settles():
    owner = runtime.TaskOwner("test")
    release = threading.Event()
    session = _BlockingSession(release)
    try:
        with runtime.bound(owner):
            with pytest.raises(CredentialAcquisitionError) as caught:
                await _provider(session).acquire({})
            assert caught.value.category is CredentialFailureCategory.TIMEOUT
            assert ACQUIRE_ROLE in owner.roles()
            assert aws_credentials.acquisitions.in_flight() == 1
    finally:
        await _settle(release)
    assert ACQUIRE_ROLE not in owner.roles()


async def test_a_second_call_waits_on_the_work_already_running():
    owner = runtime.TaskOwner("test")
    release = threading.Event()
    session = _BlockingSession(release)
    try:
        with runtime.bound(owner):
            for _ in range(3):
                with pytest.raises(CredentialAcquisitionError):
                    await _provider(session).acquire({"aws_region": "us-east-1"})
            assert session.started == 1
            assert owner.roles().count(ACQUIRE_ROLE) == 1
    finally:
        await _settle(release)


async def test_a_caller_after_settlement_gets_the_finished_result_and_new_work_later():
    release = threading.Event()
    session = _BlockingSession(release)
    release.set()
    context = await _provider(session).acquire({})
    assert context.source == "iam-role"
    await _provider(session).acquire({})
    assert session.started == 2


async def test_shutdown_reports_credential_work_that_has_not_settled():
    owner = runtime.TaskOwner("test")
    release = threading.Event()
    session = _BlockingSession(release)
    try:
        with runtime.bound(owner):
            with pytest.raises(CredentialAcquisitionError):
                await _provider(session).acquire({})
        report = await owner.shutdown(drain_seconds=0.05, cancel_seconds=0.05)
        assert ACQUIRE_ROLE in report.uncooperative
    finally:
        await _settle(release)


async def test_unowned_work_is_still_tracked():
    release = threading.Event()
    session = _BlockingSession(release)
    try:
        with pytest.raises(CredentialAcquisitionError):
            await _provider(session).acquire({})
        assert aws_credentials.acquisitions.in_flight() == 1
    finally:
        await _settle(release)
    assert aws_credentials.acquisitions.in_flight() == 0


async def test_a_late_failure_is_observed_without_its_text(caplog):
    owner = runtime.TaskOwner("test")
    release = threading.Event()
    session = _BlockingSession(release, fail_with=RuntimeError("SYNTH-SECRET-LATE-FAILURE"))
    with caplog.at_level(logging.DEBUG):
        try:
            with runtime.bound(owner):
                with pytest.raises(CredentialAcquisitionError):
                    await _provider(session).acquire({})
        finally:
            await _settle(release)
        await asyncio.sleep(0)
    assert "SYNTH-SECRET" not in caplog.text
    assert "never retrieved" not in caplog.text


async def test_timed_out_validation_stays_owned_and_is_not_started_twice(monkeypatch):
    monkeypatch.setattr(aws_validation, "_VALIDATION_SECONDS", 0.1)
    owner = runtime.TaskOwner("test")
    release = threading.Event()
    started = []

    def blocking_sts(region):
        started.append(region)
        release.wait(10)
        client = MagicMock()
        client.get_caller_identity.return_value = {"Account": "043671579834", "Arn": "arn"}
        return client

    try:
        with runtime.bound(owner), patch("app.adapters.validation.aws._get_sts_client", side_effect=blocking_sts):
            for _ in range(2):
                result = await aws_validation.validate_aws_credentials_bounded(account_id=None, region="us-west-1")
                assert result.passed is False and "timed out" in result.checks[0].message
            assert started == ["us-west-1"]
            assert VALIDATE_ROLE in owner.roles()
    finally:
        await _settle(release)
    assert VALIDATE_ROLE not in owner.roles()


async def test_concurrent_callers_get_the_session_that_was_actually_resolved():
    """Joiners of one acquisition receive the context it resolved, never a fresh unresolved session."""
    release = threading.Event()
    sessions: list[_BlockingSession] = []

    def new_session(region=None):
        session = _BlockingSession(release)
        sessions.append(session)
        return session

    provider = AwsCredentialsProvider(budgets=AwsCredentialBudgets(acquisition_seconds=5))
    provider.session = new_session  # type: ignore[method-assign]
    first = asyncio.create_task(provider.acquire({"aws_region": "us-east-1"}))
    second = asyncio.create_task(provider.acquire({"aws_region": "us-east-1"}))
    await asyncio.sleep(0.05)
    release.set()
    contexts = await asyncio.gather(first, second)
    resolved = [s for s in sessions if s.started]
    assert len(resolved) == 1
    for context in contexts:
        assert context.session is resolved[0]
        assert context.source == "iam-role"
