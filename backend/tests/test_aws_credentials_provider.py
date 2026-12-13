"""AWS credentials through the installation credentials seam (plan step 05).

The AWS provider resolves the EC2 instance profile through the SDK's own refreshable credentials: it never freezes
key material across operations, never hands a Terraform child expiring keys, refuses Google-only options instead of
ignoring them, and classifies failures without callers importing botocore. Credential acquisition is bounded (a
2-second metadata request timeout, one metadata attempt, an 8-second acquisition budget) and runs off the event
loop. A local fake instance metadata service stands in for IMDS; no real AWS endpoint is contacted.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import http.server
import json
import threading
import time
from contextlib import contextmanager

import pytest
from botocore import exceptions as boto_exc

from app.adapters.credentials import (
    create_credentials_provider,
    get_credentials_provider,
    get_google_credentials_provider,
)
from app.adapters.credentials.aws import AwsCredentialBudgets, AwsCredentialsProvider
from app.adapters.credentials.base import (
    CredentialAcquisitionError,
    CredentialFailureCategory,
    UnsupportedCredentialCapability,
)
from app.adapters.credentials.gcp import GcpCredentialsProvider
from app.exceptions import ValidationError
from app.platform import cloud_provider as cp
from app.platform.platform_config_service import PlatformConfigService

ROLE = "bioaf-app"


# --- a fake IMDSv2 ---------------------------------------------------------------------------


class _Imds(http.server.BaseHTTPRequestHandler):
    state: dict = {}

    def log_message(self, *args):
        pass

    def _reply(self, status: int, body: bytes):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_PUT(self):
        st = type(self).state
        if st.get("hang"):
            time.sleep(st["hang"])
        if self.path == "/latest/api/token":
            return self._reply(200, b"AQAEAFakeImdsSessionToken0123456789==")
        return self._reply(404, b"")

    def do_GET(self):
        st = type(self).state
        if "/iam/security-credentials" not in self.path:
            return self._reply(404, b"")
        if self.path.rstrip("/").endswith("security-credentials") or self.path.endswith("-extended/"):
            return self._reply(200, ROLE.encode())
        if st.get("error_body"):
            return self._reply(200, json.dumps(st["error_body"]).encode())
        with st["lock"]:
            st["generation"] += 1
            generation = st["generation"]
        expiry = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=st["ttl"])
        body = {
            "Code": "Success",
            "Type": "AWS-HMAC",
            "AccessKeyId": f"ASIAFAKEGEN{generation:05d}",
            "SecretAccessKey": f"canary-secret-{generation}",
            "Token": f"canary-session-token-{generation}",
            "Expiration": expiry.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "LastUpdated": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        return self._reply(200, json.dumps(body).encode())


@pytest.fixture
def isolated_aws_env(monkeypatch, tmp_path):
    """No ambient keys, profiles, containers or web identity: only the instance metadata source can answer."""
    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_SECURITY_TOKEN",
        "AWS_PROFILE",
        "AWS_DEFAULT_PROFILE",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_ROLE_ARN",
        "AWS_EC2_METADATA_DISABLED",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))


@contextmanager
def fake_imds(monkeypatch, *, ttl: int = 300, hang: float = 0.0):
    state = {"generation": 0, "ttl": ttl, "hang": hang, "lock": threading.Lock()}
    handler = type("Imds", (_Imds,), {"state": state})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("AWS_EC2_METADATA_SERVICE_ENDPOINT", f"http://127.0.0.1:{server.server_address[1]}/")
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


# --- factory dispatch ------------------------------------------------------------------------


def test_both_policy_rows_resolve_an_implemented_provider():
    assert isinstance(create_credentials_provider("gcp"), GcpCredentialsProvider)
    assert isinstance(create_credentials_provider("aws"), AwsCredentialsProvider)
    with pytest.raises(ValidationError):
        create_credentials_provider("azure")
    for cloud in cp.POLICY:
        assert create_credentials_provider(cp.POLICY[cloud]["credentials"]) is not None


@pytest.mark.asyncio
async def test_installation_getter_follows_the_resolved_cloud(monkeypatch):
    async def stored(session, keys):
        return {"cloud_provider": "aws"}

    monkeypatch.setattr(PlatformConfigService, "get_many", stored)
    await cp.load_resolved_backends(object())
    assert isinstance(get_credentials_provider(), AwsCredentialsProvider)


def test_unloaded_cache_with_bootstrap_aws_does_not_fall_back_to_gcp(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "cloud_provider", "aws")
    assert isinstance(get_credentials_provider(), AwsCredentialsProvider)


@pytest.mark.asyncio
async def test_google_getter_is_google_regardless_of_installation_cloud(monkeypatch):
    async def stored(session, keys):
        return {"cloud_provider": "aws"}

    monkeypatch.setattr(PlatformConfigService, "get_many", stored)
    await cp.load_resolved_backends(object())
    assert isinstance(get_google_credentials_provider(), GcpCredentialsProvider)


# --- unsupported capabilities ----------------------------------------------------------------


@pytest.mark.parametrize(
    "options",
    [
        {"scopes": ["https://www.googleapis.com/auth/cloud-platform"]},
        {"key_json": "{}"},
        {"lifetime": 3600},
        {"impersonate_target": "reader@example.iam.gserviceaccount.com"},
    ],
)
def test_google_only_options_fail_visibly_on_aws(options):
    with pytest.raises(UnsupportedCredentialCapability) as caught:
        AwsCredentialsProvider().load_credentials({"aws_region": "us-east-1"}, **options)
    assert caught.value.backend == "aws"
    assert AwsCredentialsProvider().failure_category(caught.value) is CredentialFailureCategory.UNSUPPORTED


def test_no_bearer_token_on_aws():
    with pytest.raises(UnsupportedCredentialCapability):
        AwsCredentialsProvider().bearer_token(object())


# --- refresh-aware credentials ----------------------------------------------------------------


def test_instance_role_credentials_rotate_without_restart(monkeypatch, isolated_aws_env):
    with fake_imds(monkeypatch, ttl=1800):
        session = AwsCredentialsProvider().load_credentials({"aws_region": "us-west-2"})
        assert session.region_name == "us-west-2"
        credentials = session.get_credentials()
        assert credentials.method == "iam-role"
        first = credentials.get_frozen_credentials().access_key
        # Still valid: the same rotation is reused, not re-fetched per use.
        assert session.get_credentials().get_frozen_credentials().access_key == first
        # Twenty minutes later (injected SDK clock) the rotation is inside the refresh window: the same session,
        # with no restart or new provider, serves the instance role's next credentials.
        later = credentials._time_fetcher() + dt.timedelta(minutes=20)
        credentials._time_fetcher = lambda: later
        second = session.get_credentials().get_frozen_credentials().access_key
        assert second != first
        assert {first[:11], second[:11]} == {"ASIAFAKEGEN"}


def test_concurrent_refresh_keeps_one_principal(monkeypatch, isolated_aws_env):
    with fake_imds(monkeypatch, ttl=300) as state:
        credentials = AwsCredentialsProvider().load_credentials({}).get_credentials()
        keys: list[str] = []

        def use():
            keys.append(credentials.get_frozen_credentials().access_key)

        threads = [threading.Thread(target=use) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert len(keys) == 8
        assert all(k.startswith("ASIAFAKEGEN") for k in keys)
        assert state["generation"] >= 1


@pytest.mark.asyncio
async def test_acquisition_resolves_the_instance_role_off_the_event_loop(monkeypatch, isolated_aws_env):
    with fake_imds(monkeypatch, ttl=3600, hang=0.3):
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.02)
                ticks += 1

        task = asyncio.create_task(ticker())
        try:
            context = await AwsCredentialsProvider().acquire({"aws_region": "eu-west-1"})
        finally:
            task.cancel()
        assert context.source == "iam-role"
        assert context.region == "eu-west-1"
        assert ticks >= 5
        # The context exposes the refreshable session, never a key snapshot.
        assert not any("canary" in repr(v) for v in vars(context).values())


@pytest.mark.asyncio
async def test_acquisition_is_bounded_when_metadata_hangs(monkeypatch, isolated_aws_env):
    budgets = AwsCredentialBudgets(metadata_timeout=1, acquisition_seconds=1.5)
    with fake_imds(monkeypatch, hang=4.0) as state:
        started = time.monotonic()
        with pytest.raises(CredentialAcquisitionError) as caught:
            await AwsCredentialsProvider(budgets=budgets).acquire({})
        assert time.monotonic() - started < 2.5
        # IMDSv2 only: a failed token request is not followed by an unauthenticated IMDSv1 credentials read.
        assert state["generation"] == 0
    assert caught.value.category in {CredentialFailureCategory.UNAVAILABLE, CredentialFailureCategory.TIMEOUT}


@pytest.mark.asyncio
async def test_a_failed_refresh_response_never_reaches_errors_or_logs(monkeypatch, isolated_aws_env, caplog):
    import logging

    with fake_imds(monkeypatch) as state, caplog.at_level(logging.DEBUG, logger="bioaf"):
        state["error_body"] = {"Code": "AssumeRoleUnauthorizedAccess", "Message": "SYNTH-SECRET-IMDS-CANARY"}
        with pytest.raises(CredentialAcquisitionError) as caught:
            await AwsCredentialsProvider().acquire({})
    assert caught.value.category is CredentialFailureCategory.UNAVAILABLE
    assert "SYNTH-SECRET" not in str(caught.value)
    assert "SYNTH-SECRET" not in caplog.text
    # Raised "from None": no chained provider exception carries the response onward either.
    assert caught.value.__cause__ is None


def test_fixed_budgets_are_the_plan_values():
    budgets = AwsCredentialBudgets()
    assert (budgets.metadata_timeout, budgets.metadata_attempts, budgets.acquisition_seconds) == (2.0, 1, 8.0)
    assert (budgets.sts_connect_timeout, budgets.sts_read_timeout, budgets.sts_total_max_attempts) == (2.0, 5.0, 2)
    assert budgets.validation_seconds == 20.0


def test_clients_carry_the_bounded_timeouts_and_retries(monkeypatch, isolated_aws_env):
    with fake_imds(monkeypatch):
        client = AwsCredentialsProvider().client("sts", "us-east-1")
    config = client.meta.config
    assert (config.connect_timeout, config.read_timeout) == (2.0, 5.0)
    assert config.retries["total_max_attempts"] == 2
    assert config.retries["mode"] == "standard"


# --- subprocess authentication ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_subprocess_env_is_region_only_so_the_child_refreshes_itself(monkeypatch, isolated_aws_env):
    with fake_imds(monkeypatch):
        provider = AwsCredentialsProvider()
        provider.load_credentials({}).get_credentials().get_frozen_credentials()  # parent has resolved keys
        env, cleanup = await provider.build_subprocess_env({"aws_region": "ap-south-1"})
        await cleanup()
    assert env == {"AWS_REGION": "ap-south-1", "AWS_DEFAULT_REGION": "ap-south-1"}


@pytest.mark.asyncio
async def test_subprocess_env_keeps_the_existing_default_region():
    env, cleanup = await AwsCredentialsProvider().build_subprocess_env({})
    await cleanup()
    assert env == {"AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1"}


# --- classification ---------------------------------------------------------------------------


def _client_error(code: str, status: int = 400) -> boto_exc.ClientError:
    return boto_exc.ClientError(
        {"Error": {"Code": code, "Message": "canary-secret text"}, "ResponseMetadata": {"HTTPStatusCode": status}},
        "GetCallerIdentity",
    )


@pytest.mark.parametrize(
    "exc, kind, category, denied",
    [
        (boto_exc.NoCredentialsError(), "auth", CredentialFailureCategory.UNAVAILABLE, False),
        (boto_exc.CredentialRetrievalError(provider="iam-role", error_msg="x"), "auth", "unavailable", False),
        (boto_exc.PartialCredentialsError(provider="env", cred_var="x"), "auth", "auth", False),
        (_client_error("ExpiredToken", 403), "auth", "auth", False),
        (_client_error("InvalidClientTokenId", 403), "auth", "auth", False),
        (_client_error("AccessDenied", 403), None, "denied", True),
        (_client_error("AccessDeniedException", 400), None, "denied", True),
        (boto_exc.ConnectTimeoutError(endpoint_url="https://sts"), "timeout", "timeout", False),
        (boto_exc.ReadTimeoutError(endpoint_url="https://sts"), "timeout", "timeout", False),
        (boto_exc.EndpointConnectionError(endpoint_url="https://sts"), "transport", "transport", False),
        (boto_exc.ConnectionClosedError(endpoint_url="https://sts"), "transport", "transport", False),
        (boto_exc.MetadataRetrievalError(error_msg="no token"), "transport", "unavailable", False),
        (ValueError("unrelated"), None, None, False),
    ],
)
def test_failures_are_classified_without_the_caller_importing_botocore(exc, kind, category, denied):
    provider = AwsCredentialsProvider()
    assert provider.credential_failure_kind(exc) == kind
    assert provider.failure_category(exc) == (CredentialFailureCategory(category) if category else None)
    assert provider.is_permission_denied(exc) is denied


def test_gcp_provider_shares_the_category_contract():
    from google.api_core import exceptions as gapi
    from google.auth import exceptions as gauth

    provider = GcpCredentialsProvider()
    assert provider.failure_category(gauth.RefreshError("x")) is CredentialFailureCategory.AUTH
    assert provider.failure_category(gapi.Forbidden("x")) is CredentialFailureCategory.DENIED
    assert provider.failure_category(gauth.TransportError("x")) is CredentialFailureCategory.TRANSPORT
    assert provider.failure_category(ValueError("x")) is None
