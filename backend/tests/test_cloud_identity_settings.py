"""Optional bootstrap identity settings: BIOAF_CLOUD_PROVIDER, BIOAF_AWS_ACCOUNT_ID, BIOAF_AWS_REGION.

They are optional additions: unset (or empty) leaves every existing installation exactly as it was. A set value
must be valid, and a rejected value is reported by setting name only, never by the value supplied.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.platform.cloud_provider import SUPPORTED_CLOUD_PROVIDERS
from app.settings_contract import (
    ACCEPTED_CLOUD_PROVIDERS,
    describe_settings_error,
    parse_aws_account_id,
    parse_aws_region,
    parse_cloud_provider,
)


def _settings(**values) -> Settings:
    return Settings(_env_file=None, compute_mode="local", **values)  # type: ignore[call-arg]  # pydantic-settings option


def test_unset_identity_settings_are_empty():
    loaded = _settings()
    assert loaded.cloud_provider == ""
    assert loaded.aws_account_id == ""
    assert loaded.aws_region == ""


@pytest.mark.parametrize("raw, expected", [("aws", "aws"), (" AWS ", "aws"), ("gcp", "gcp"), ("", ""), ("  ", "")])
def test_cloud_provider_is_normalized_and_empty_means_absent(raw, expected):
    assert parse_cloud_provider(raw) == expected
    assert _settings(cloud_provider=raw).cloud_provider == expected


def test_accepted_clouds_are_the_policy_clouds():
    assert set(ACCEPTED_CLOUD_PROVIDERS) == set(SUPPORTED_CLOUD_PROVIDERS)


@pytest.mark.parametrize(
    "field, raw",
    [
        ("cloud_provider", "azure-canary"),
        ("aws_account_id", "12345-canary"),
        ("aws_account_id", "1234567890123"),
        ("aws_region", "US East canary"),
        ("aws_region", "us-east-1;canary"),
    ],
)
def test_invalid_identity_value_is_rejected_without_echoing_it(field, raw):
    with pytest.raises(ValidationError) as caught:
        _settings(**{field: raw})
    message = describe_settings_error(caught.value)
    assert f"BIOAF_{field.upper()}" in message
    assert "canary" not in message
    assert raw not in message


def test_valid_aws_account_and_region_are_kept():
    loaded = _settings(cloud_provider="aws", aws_account_id=" 043671579834 ", aws_region="us-west-2")
    assert loaded.aws_account_id == "043671579834"
    assert loaded.aws_region == "us-west-2"
    assert parse_aws_account_id("") == ""
    assert parse_aws_region("") == ""
    assert parse_aws_region("ap-southeast-1") == "ap-southeast-1"
    assert parse_aws_region("us-gov-west-1") == "us-gov-west-1"
