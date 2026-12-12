"""AWS SDK log records never carry provider text out of the process (plan step 05 security requirements).

botocore logs a failed mandatory credential refresh at WARNING with ``exc_info``, and urllib3 logs retries with the
request URL (which can be a signed URL). Those loggers have no handler of their own, so Python's last-resort handler
used to print the full record, traceback included, to stderr. The application now routes the AWS SDK stack's
records through its own logger with only controlled fields: SDK logger name, level, code location and exception
type. Never the message arguments, the exception text or a traceback.
"""

from __future__ import annotations

import datetime as dt
import logging

import pytest
from botocore.credentials import RefreshableCredentials

from app.logging_config import configure_logging

CANARY = "SYNTH-SECRET-SDK-LOG-CANARY"


@pytest.fixture
def app_logging(capfd):
    """Configure application logging inside the test call, once capfd's call-phase stream is in place."""
    return lambda: configure_logging(debug=False)


def _output(capfd) -> str:
    captured = capfd.readouterr()
    return captured.out + captured.err


def test_a_failed_mandatory_refresh_logs_no_exception_text(app_logging, capfd):
    app_logging()

    def refresh():
        raise RuntimeError(f"{CANARY} upstream body")

    now = dt.datetime.now(dt.UTC)
    credentials = RefreshableCredentials(
        access_key="AKIAFAKE",
        secret_key="secret",
        token="token",
        expiry_time=now + dt.timedelta(minutes=1),  # inside the mandatory refresh window
        refresh_using=refresh,
        method="iam-role",
    )
    with pytest.raises(RuntimeError):
        credentials.get_frozen_credentials()
    output = _output(capfd)
    assert CANARY not in output
    assert "Traceback" not in output
    assert "botocore.credentials" in output
    assert "RuntimeError" in output


def test_a_urllib3_retry_line_logs_no_url(app_logging, capfd):
    app_logging()
    logging.getLogger("urllib3.connectionpool").warning(
        "Retrying (%r) after connection broken by '%r': %s",
        "Retry(total=1)",
        OSError("reset"),
        f"/bucket/key?X-Amz-Signature={CANARY}",
    )
    output = _output(capfd)
    assert CANARY not in output
    assert "urllib3.connectionpool" in output


@pytest.mark.parametrize("name", ["botocore", "boto3", "s3transfer", "urllib3"])
def test_each_aws_sdk_logger_is_sanitized(app_logging, capfd, name):
    app_logging()
    try:
        raise ValueError(CANARY)
    except ValueError:
        logging.getLogger(f"{name}.child").error("failed: %s", CANARY, exc_info=True)
    output = _output(capfd)
    assert CANARY not in output
    assert f"{name}.child" in output
    assert "ValueError" in output


def test_sdk_debug_noise_is_not_forwarded(app_logging, capfd):
    app_logging()
    logging.getLogger("botocore.endpoint").debug("Sending http request: %s", CANARY)
    logging.getLogger("botocore.endpoint").info("info: %s", CANARY)
    assert CANARY not in _output(capfd)


def test_configuring_twice_forwards_each_record_once(app_logging, capfd):
    app_logging()
    configure_logging(debug=False)
    logging.getLogger("botocore.credentials").warning("once")
    assert _output(capfd).count("botocore.credentials") == 1
