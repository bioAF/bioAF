"""Google-only callers select Google credentials whatever cloud hosts the installation (plan step 05).

Google Sheets is an external Google integration, and the Cloud Build REST helper, GCP validation, the BigQuery
billing check and GKE credentials are Google-only adapters. On an AWS installation they must keep Google's
credentials and error semantics rather than dispatching to the installation's AWS provider (which has no OAuth
scopes, impersonation or bearer tokens, and before this step raised for every caller). Responses are the same as
on GCP: an unconfigured reader keeps HTTP 400 and its setup message; Google credential failures keep their 502.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio
from google.auth import exceptions as google_auth_exceptions
from sqlalchemy import text

from app.adapters.credentials.gcp import GcpCredentialsProvider
from app.platform import cloud_provider as cp
from app.platform.platform_config_service import PlatformConfigService
from app.services import google_sheets_errors as sheets_errors

READER_EMAIL = "bioaf-reader-abc1@proj.iam.gserviceaccount.com"
SHEET_URL = "https://docs.google.com/spreadsheets/d/abc123/edit"
NOT_CONFIGURED = "Google Sheets reader service account is not configured. Set it up in Settings > Integrations > GCP."


@pytest_asyncio.fixture
async def aws_installation(session):
    await PlatformConfigService.set(session, "cloud_provider", "aws")
    await session.commit()
    await cp.load_resolved_backends(session)
    assert cp.backend_for("credentials") == "aws"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


async def _seed_keyless_reader(session):
    await session.execute(
        text("""
        INSERT INTO platform_config (key, value) VALUES
            ('sheets_reader_sa_email', :email),
            ('sheets_reader_sa_created', 'true'),
            ('gcp_credential_source', 'vm_default')
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
        """).bindparams(email=READER_EMAIL)
    )
    await session.commit()


@pytest.mark.asyncio
async def test_reader_credentials_use_google_impersonation_on_an_aws_installation(session, aws_installation):
    from app.services import sheets_reader_sa_service

    await _seed_keyless_reader(session)
    with patch.object(GcpCredentialsProvider, "load_credentials", return_value="google-creds") as load:
        creds = await sheets_reader_sa_service.get_reader_credentials(session)
    assert creds == "google-creds"
    assert load.call_args.kwargs["impersonate_target"] == READER_EMAIL
    assert load.call_args.kwargs["scopes"] == ["https://www.googleapis.com/auth/spreadsheets.readonly"]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["header", "preview", "confirm"])
async def test_unconfigured_reader_keeps_the_exact_400_on_aws(client, admin_token, session, aws_installation, route):
    if route == "header":
        response = await client.post(
            "/api/v1/sheets/preview", json={"sheet_url": SHEET_URL}, headers=_auth(admin_token)
        )
    else:
        exp = await client.post("/api/experiments", json={"name": "Sheets on AWS"}, headers=_auth(admin_token))
        exp_id = exp.json()["id"]
        body = {"sheet_url": SHEET_URL}
        if route == "confirm":
            body["column_mappings"] = {}
        suffix = "preview" if route == "preview" else "confirm"
        response = await client.post(f"/api/v1/sheets/{exp_id}/samples/{suffix}", json=body, headers=_auth(admin_token))
    assert response.status_code == 400
    assert response.json()["detail"] == NOT_CONFIGURED


@pytest.mark.asyncio
async def test_google_refresh_failure_keeps_its_502_on_aws(client, admin_token, session, aws_installation):
    await _seed_keyless_reader(session)
    with patch.object(
        GcpCredentialsProvider,
        "load_credentials",
        side_effect=google_auth_exceptions.RefreshError("SYNTH-SECRET-PROVIDER-BODY refresh denied"),
    ):
        response = await client.post(
            "/api/v1/sheets/preview", json={"sheet_url": SHEET_URL}, headers=_auth(admin_token)
        )
    assert response.status_code == 502, response.text
    assert "SYNTH-SECRET" not in response.text
    assert "aws" not in response.text.lower()


@pytest.mark.asyncio
async def test_error_classification_is_googles_on_aws(aws_installation):
    failure = sheets_errors.classify(google_auth_exceptions.RefreshError("x"), sheets_errors.CREDENTIALS)
    assert failure.category == sheets_errors.UPSTREAM_AUTH
    failure = sheets_errors.classify(google_auth_exceptions.TransportError("x"), sheets_errors.CREDENTIALS)
    assert failure.category == sheets_errors.UNAVAILABLE
    built = sheets_errors.classify_credential_construction(google_auth_exceptions.DefaultCredentialsError("x"))
    assert built is not None and built.category == sheets_errors.UPSTREAM_AUTH


@pytest.mark.asyncio
async def test_cloud_build_rest_helper_mints_a_google_token_on_aws(aws_installation):
    from app.adapters.image_build import gcp as cloud_build

    response = MagicMock()
    response.read.return_value = json.dumps({"ok": True}).encode()
    response.__enter__ = lambda s: s
    response.__exit__ = lambda *a: False
    with (
        patch.object(GcpCredentialsProvider, "bearer_token", return_value="google-token") as token,
        patch("urllib.request.urlopen", return_value=response) as opened,
    ):
        assert cloud_build.authorized_request(object(), "GET", "https://cloudbuild.googleapis.com/v1/x") == {"ok": True}
    token.assert_called_once()
    assert opened.call_args.args[0].get_header("Authorization") == "Bearer google-token"


@pytest.mark.asyncio
async def test_gke_legacy_key_credentials_are_googles_on_aws(session, aws_installation):
    from app.services import stack_deployment

    await PlatformConfigService.set(session, "gcp_credential_source", "service_account_key")
    await PlatformConfigService.set(session, "gcp_service_account_key", '{"type": "service_account"}')
    await session.commit()
    with patch.object(GcpCredentialsProvider, "load_credentials", return_value="gke-creds"):
        assert await stack_deployment._get_gke_credentials(session) == "gke-creds"


@pytest.mark.asyncio
async def test_gcp_validation_uses_google_credentials_on_aws(aws_installation):
    from app.adapters.validation import gcp as gcp_validation

    assert isinstance(gcp_validation.get_credentials_provider(), GcpCredentialsProvider)


@pytest.mark.asyncio
async def test_billing_export_permission_check_is_googles_on_aws(aws_installation):
    from google.api_core import exceptions as gapi

    from app.api import billing_export

    assert isinstance(billing_export.get_credentials_provider(), GcpCredentialsProvider)
    assert billing_export.get_credentials_provider().is_permission_denied(gapi.Forbidden("x"))
