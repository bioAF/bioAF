"""AWS credential validation: sanitized, classified, bounded, off the event loop (plan step 05).

The check names, pass/fail results, response schema and HTTP status are unchanged. What changes is that a failed
STS call no longer returns (or stores in ``aws_validation_status``) the raw exception text, which can carry provider
detail; the message is a fixed, category-specific one with an actionable next step. The STS call is built from the
AWS credentials provider (bounded timeouts and retries) and the API runs it off the event loop within 20 seconds.
"""

from __future__ import annotations

import asyncio
import logging
import time
from unittest.mock import MagicMock, patch

import pytest
from botocore import exceptions as boto_exc
from sqlalchemy import text

from app.adapters.validation import aws as aws_validation

CANARY = "SYNTH-SECRET-AWS-CANARY"
_STS_PATCH = "app.adapters.validation.aws._get_sts_client"


def _client_error(code: str, status: int) -> boto_exc.ClientError:
    return boto_exc.ClientError(
        {"Error": {"Code": code, "Message": f"{CANARY} detail"}, "ResponseMetadata": {"HTTPStatusCode": status}},
        "GetCallerIdentity",
    )


FAILURES = {
    "unavailable": (boto_exc.NoCredentialsError(), "instance profile"),
    "metadata": (boto_exc.MetadataRetrievalError(error_msg=CANARY), "instance profile"),
    "auth": (_client_error("ExpiredToken", 403), "rejected"),
    "denied": (_client_error("AccessDenied", 403), "sts:GetCallerIdentity"),
    "timeout": (boto_exc.ConnectTimeoutError(endpoint_url=f"https://sts.amazonaws.com/?{CANARY}"), "timed out"),
    "transport": (boto_exc.EndpointConnectionError(endpoint_url=f"https://sts.amazonaws.com/?{CANARY}"), "reach"),
    "unexpected": (RuntimeError(f"{CANARY} boom"), "RuntimeError"),
}


@pytest.mark.parametrize("label", list(FAILURES))
def test_failed_identity_call_is_one_sanitized_actionable_check(label):
    exc, fragment = FAILURES[label]
    sts = MagicMock()
    sts.get_caller_identity.side_effect = exc
    with patch(_STS_PATCH, return_value=sts):
        result = aws_validation.validate_aws_credentials(account_id="043671579834", region="us-west-1")
    assert result.passed is False
    assert [c.name for c in result.checks] == ["credentials"]
    message = result.checks[0].message
    assert message.startswith("Could not resolve AWS credentials")
    assert CANARY not in message
    assert fragment in message
    assert result.account_id is None


def test_client_construction_failure_is_sanitized_too():
    with patch(_STS_PATCH, side_effect=boto_exc.MetadataRetrievalError(error_msg=CANARY)):
        result = aws_validation.validate_aws_credentials(account_id=None, region="us-east-1")
    assert result.passed is False
    assert CANARY not in result.checks[0].message


def test_sts_client_comes_from_the_bounded_aws_provider(monkeypatch):
    built = {}

    def fake_client(self, service, region=None, *, session=None):
        built.update(service=service, region=region, budgets=self.budgets)
        return MagicMock()

    from app.adapters.credentials.aws import AwsCredentialsProvider

    monkeypatch.setattr(AwsCredentialsProvider, "client", fake_client)
    aws_validation._get_sts_client("eu-central-1")
    assert built["service"] == "sts"
    assert built["region"] == "eu-central-1"
    assert built["budgets"].sts_read_timeout == 5.0


@pytest.mark.asyncio
async def test_bounded_validation_runs_off_the_event_loop():
    def slow_sts(region):
        time.sleep(0.3)
        client = MagicMock()
        client.get_caller_identity.return_value = {"Account": "043671579834", "Arn": "arn:aws:sts::1:assumed-role/x"}
        return client

    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    task = asyncio.create_task(ticker())
    try:
        with patch(_STS_PATCH, side_effect=slow_sts):
            result = await aws_validation.validate_aws_credentials_bounded(
                account_id="043671579834", region="us-west-1"
            )
    finally:
        task.cancel()
    assert result.passed is True
    assert ticks >= 5


@pytest.mark.asyncio
async def test_bounded_validation_reports_a_timeout_within_budget(monkeypatch):
    monkeypatch.setattr(aws_validation, "_VALIDATION_SECONDS", 0.2)

    def hung_sts(region):
        time.sleep(1.0)
        return MagicMock()

    started = time.monotonic()
    with patch(_STS_PATCH, side_effect=hung_sts):
        result = await aws_validation.validate_aws_credentials_bounded(account_id=None, region="us-west-1")
    assert time.monotonic() - started < 0.9
    assert result.passed is False
    assert [c.name for c in result.checks] == ["credentials"]
    assert "timed out" in result.checks[0].message


async def _seed(session):
    await session.execute(
        text("""
        INSERT INTO platform_config (key, value) VALUES
            ('aws_account_id', '043671579834'), ('aws_region', 'us-west-1')
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
        """)
    )
    await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["unavailable", "denied", "unexpected"])
async def test_api_response_storage_and_logs_carry_no_provider_text(client, admin_token, session, caplog, label):
    await _seed(session)
    sts = MagicMock()
    sts.get_caller_identity.side_effect = FAILURES[label][0]
    with caplog.at_level(logging.DEBUG), patch(_STS_PATCH, return_value=sts):
        response = await client.post(
            "/api/v1/settings/aws/validate", headers={"Authorization": f"Bearer {admin_token}"}
        )
    assert response.status_code == 200
    body = response.json()
    assert body["passed"] is False
    assert body["checks"][0]["name"] == "credentials"
    assert CANARY not in response.text
    stored = (
        await session.execute(text("SELECT value FROM platform_config WHERE key='aws_validation_status'"))
    ).scalar()
    assert CANARY not in stored
    assert CANARY not in caplog.text
