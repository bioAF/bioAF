"""SMTP sends verify the server certificate before credentials leave bioAF (F-01 / TLS-16).

Each of the three send sites (account email, notification channel, administrator test email) is driven against a
real local SMTP server. The server records whether TLS came up and whether AUTH arrived, so the assertions are about
what reached the wire, not which smtplib call was made. Trust is granted the way an operator does it: the process
trust store via ``SSL_CERT_FILE``.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.config import settings
from app.services import email_service
from app.services.email_service import EmailService
from app.services.notification_channels import email_adapter
from app.services.notification_channels.email_adapter import EmailChannel
from tests.support import tls_certs
from tests.support.smtp_server import SmtpServer

HOST = "localhost"


@pytest.fixture
def certs(tmp_path):
    return tls_certs.issue(tmp_path, [HOST])


@pytest.fixture
def trusted(certs, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", str(certs.ca))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    return certs


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr(email_service.time, "sleep", lambda _s: None)

    async def _no_sleep(_s):
        return None

    monkeypatch.setattr(email_adapter.asyncio, "sleep", _no_sleep)


@pytest.fixture
def smtp(monkeypatch):
    servers: list[SmtpServer] = []

    def start(mode: str, encryption: str, ctx=None, **kwargs) -> SmtpServer:
        server = SmtpServer(mode=mode, server_context=ctx, **kwargs)
        servers.append(server)
        for name, value in {
            "smtp_host": HOST,
            "smtp_port": server.port,
            "smtp_username": "mailer",
            "smtp_password": "s3cret",
            "smtp_from_address": "noreply@example.com",
            "smtp_encryption": encryption,
            "smtp_configured": True,
        }.items():
            monkeypatch.setattr(settings, name, value)
        return server

    yield start
    for server in servers:
        server.close()


async def _send_via(site: str, client: AsyncClient | None = None, token: str | None = None) -> bool:
    if site == "account":
        return EmailService.send_email("someone@example.com", "subject", "<p>hi</p>")
    if site == "notification":
        return await EmailChannel.deliver("someone@example.com", "title", "message", "info")
    resp = await client.post(
        "/api/bootstrap/test-smtp",
        json={"to": "someone@example.com"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    return resp.json()["status"] == "sent"


SITES = ["account", "notification", "test_email"]


@pytest.mark.asyncio
@pytest.mark.parametrize("site", SITES)
async def test_starttls_with_a_trusted_certificate_delivers_after_tls(
    site, trusted, smtp, no_wait, client, admin_token
):
    server = smtp("starttls", "starttls", trusted.server_context())
    assert await _send_via(site, client, admin_token)
    assert server.events[:2] == ["tls", "auth:mailer"]
    assert server.messages


@pytest.mark.asyncio
@pytest.mark.parametrize("site", SITES)
async def test_implicit_tls_with_a_trusted_certificate_delivers(site, trusted, smtp, no_wait, client, admin_token):
    server = smtp("implicit", "ssl", trusted.server_context())
    assert await _send_via(site, client, admin_token)
    assert server.events[:2] == ["tls", "auth:mailer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("site", SITES)
async def test_starttls_to_an_untrusted_issuer_sends_no_credentials(site, certs, smtp, no_wait, client, admin_token):
    server = smtp("starttls", "starttls", certs.server_context())
    assert not await _send_via(site, client, admin_token)
    assert not server.authenticated
    assert not server.messages


@pytest.mark.asyncio
@pytest.mark.parametrize("site", SITES)
async def test_implicit_tls_to_an_untrusted_issuer_sends_no_credentials(
    site, certs, smtp, no_wait, client, admin_token
):
    server = smtp("implicit", "ssl", certs.server_context())
    assert not await _send_via(site, client, admin_token)
    assert not server.authenticated
    assert not server.messages


@pytest.mark.asyncio
@pytest.mark.parametrize("site", SITES)
async def test_a_certificate_for_another_host_sends_no_credentials(
    site, tmp_path, smtp, no_wait, monkeypatch, client, admin_token
):
    other = tls_certs.issue(tmp_path / "other", ["mail.other.example"])
    monkeypatch.setenv("SSL_CERT_FILE", str(other.ca))
    server = smtp("starttls", "starttls", other.server_context())
    assert not await _send_via(site, client, admin_token)
    assert not server.authenticated


@pytest.mark.asyncio
@pytest.mark.parametrize("site", SITES)
async def test_starttls_not_offered_fails_without_plaintext_login(site, trusted, smtp, no_wait, client, admin_token):
    server = smtp("starttls", "starttls", trusted.server_context(), offer_starttls=False)
    assert not await _send_via(site, client, admin_token)
    assert not server.authenticated


@pytest.mark.asyncio
@pytest.mark.parametrize("site", SITES)
async def test_explicit_plaintext_mode_is_unchanged(site, smtp, no_wait, client, admin_token):
    server = smtp("plain", "none")
    assert await _send_via(site, client, admin_token)
    assert server.events[0] == "auth:mailer"


@pytest.mark.asyncio
async def test_the_test_email_names_a_certificate_failure_plainly(certs, smtp, client, admin_token):
    smtp("starttls", "starttls", certs.server_context())
    resp = await client.post(
        "/api/bootstrap/test-smtp",
        json={"to": "someone@example.com"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    detail = resp.json()["detail"]
    assert resp.json()["status"] == "failed"
    assert "certificate" in detail.lower()
    assert "Traceback" not in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("site", SITES)
async def test_an_unrecognized_mode_requires_starttls_instead_of_plaintext(site, smtp, no_wait, client, admin_token):
    """Only the explicit ``none`` mode sends in plaintext; an unknown stored value is treated as STARTTLS."""
    server = smtp("plain", "tls")
    assert not await _send_via(site, client, admin_token)
    assert not server.authenticated


@pytest.mark.asyncio
async def test_the_test_email_names_a_missing_starttls_plainly(trusted, smtp, client, admin_token):
    smtp("starttls", "starttls", trusted.server_context(), offer_starttls=False)
    resp = await client.post(
        "/api/bootstrap/test-smtp",
        json={"to": "someone@example.com"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.json()["status"] == "failed"
    assert "STARTTLS" in resp.json()["detail"]
