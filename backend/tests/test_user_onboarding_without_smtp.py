"""Bringing a second user into an installation, with and without SMTP.

Creating an account and delivering its invitation email are separate outcomes. Without SMTP an
administrator finishes onboarding with the existing Set Password Manually and Activate actions,
and the new user signs in. A send that did not happen is never reported as sent.
"""

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.models.audit_log import AuditLog
from app.services.email_service import EmailService


def _smtp(monkeypatch, *, configured: bool, sends: bool = True) -> list[str]:
    """Stub SMTP availability and the invitation send; returns the recipients actually sent to."""
    sent: list[str] = []

    def send(to, link, org):
        # The real send declines without SMTP.
        if configured and sends:
            sent.append(to)
            return True
        return False

    monkeypatch.setattr(EmailService, "is_configured", staticmethod(lambda: configured))
    monkeypatch.setattr(EmailService, "send_invitation", staticmethod(send))
    return sent


async def _invite(client: AsyncClient, token: str, email: str, role_id: int):
    return await client.post(
        "/api/users", json={"email": email, "role_id": role_id}, headers={"Authorization": f"Bearer {token}"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "sends", "outcome"),
    [(False, False, "not_configured"), (True, True, "sent"), (True, False, "failed")],
)
async def test_invite_reports_account_and_email_delivery_separately(
    client: AsyncClient, admin_token: str, admin_user, monkeypatch, configured, sends, outcome
):
    _smtp(monkeypatch, configured=configured, sends=sends)

    resp = await _invite(client, admin_token, "second@test.com", admin_user._test_role_map["bench"])

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "invited"
    assert body["invitation_email"] == outcome
    listed = await client.get("/api/users", headers={"Authorization": f"Bearer {admin_token}"})
    assert "second@test.com" in [u["email"] for u in listed.json()["users"]]


@pytest.mark.asyncio
async def test_bulk_invite_reports_delivery_per_account(client: AsyncClient, admin_token: str, admin_user, monkeypatch):
    _smtp(monkeypatch, configured=False)
    role = admin_user._test_role_map["bench"]

    resp = await client.post(
        "/api/users/bulk-invite",
        json={"invites": [{"email": "b1@test.com", "role_id": role}, {"email": "admin@test.com", "role_id": role}]},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    assert resp.status_code == 200
    results = {r["email"]: r for r in resp.json()["results"]}
    assert results["b1@test.com"]["status"] == "invited"
    assert results["b1@test.com"]["invitation_email"] == "not_configured"
    assert results["admin@test.com"]["status"] == "already_exists"
    assert results["admin@test.com"].get("invitation_email") is None
    assert resp.json()["total_invited"] == 1


async def _resend(client: AsyncClient, token: str, user_id: int):
    return await client.post(f"/api/users/{user_id}/resend-invite", headers={"Authorization": f"Bearer {token}"})


async def _resend_audits(session, user_id: int) -> int:
    rows = await session.execute(
        select(AuditLog).where(AuditLog.action == "resend_invite", AuditLog.entity_id == user_id)
    )
    return len(rows.scalars().all())


@pytest.mark.asyncio
async def test_resend_without_smtp_is_refused_and_not_reported_sent(
    client: AsyncClient, admin_token: str, admin_user, session, monkeypatch
):
    sent = _smtp(monkeypatch, configured=False)
    user_id = (await _invite(client, admin_token, "second@test.com", admin_user._test_role_map["bench"])).json()["id"]

    resp = await _resend(client, admin_token, user_id)

    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "resent" not in detail.lower()
    assert "Set Password Manually" in detail and "Activate" in detail
    assert sent == []
    assert await _resend_audits(session, user_id) == 0


@pytest.mark.asyncio
async def test_resend_reports_a_failed_send(client: AsyncClient, admin_token: str, admin_user, session, monkeypatch):
    _smtp(monkeypatch, configured=True, sends=False)
    user_id = (await _invite(client, admin_token, "second@test.com", admin_user._test_role_map["bench"])).json()["id"]

    resp = await _resend(client, admin_token, user_id)

    assert resp.status_code == 502
    assert "resent" not in resp.json()["detail"].lower()
    assert await _resend_audits(session, user_id) == 0


@pytest.mark.asyncio
async def test_resend_with_working_smtp_still_resends(
    client: AsyncClient, admin_token: str, admin_user, session, monkeypatch
):
    sent = _smtp(monkeypatch, configured=True)
    user_id = (await _invite(client, admin_token, "second@test.com", admin_user._test_role_map["bench"])).json()["id"]

    resp = await _resend(client, admin_token, user_id)

    assert resp.status_code == 200
    assert resp.json()["message"] == "Invitation resent"
    assert sent == ["second@test.com", "second@test.com"]
    assert await _resend_audits(session, user_id) == 1


async def _login(client: AsyncClient, email: str, password: str):
    return await client.post("/api/auth/login", json={"email": email, "password": password})


@pytest.mark.asyncio
async def test_second_user_signs_in_without_smtp_through_password_then_activate(
    client: AsyncClient, admin_token: str, admin_user, monkeypatch
):
    """Invite, Set Password Manually, Activate, sign in: each step is a distinct confirmed result."""
    _smtp(monkeypatch, configured=False)
    auth = {"Authorization": f"Bearer {admin_token}"}
    user_id = (await _invite(client, admin_token, "second@test.com", admin_user._test_role_map["bench"])).json()["id"]

    set_pw = await client.post(
        f"/api/users/{user_id}/admin-reset-password",
        json={"mode": "temporary", "temporary_password": "Handed-over-1"},
        headers=auth,
    )
    assert set_pw.status_code == 200

    # Password set, account still invited: sign-in is refused and says what is missing.
    refused = await _login(client, "second@test.com", "Handed-over-1")
    assert refused.status_code == 403
    assert "administrator" in refused.json()["detail"].lower()
    assert "activate" in refused.json()["detail"].lower()

    activated = await client.post(f"/api/users/{user_id}/activate", headers=auth)
    assert activated.status_code == 200
    assert activated.json()["status"] == "active"

    signed_in = await _login(client, "second@test.com", "Handed-over-1")
    assert signed_in.status_code == 200
    assert "access_token" in signed_in.json()


@pytest.mark.asyncio
async def test_activated_account_without_a_known_password_cannot_sign_in(
    client: AsyncClient, admin_token: str, admin_user, monkeypatch
):
    _smtp(monkeypatch, configured=False)
    user_id = (await _invite(client, admin_token, "second@test.com", admin_user._test_role_map["bench"])).json()["id"]
    await client.post(f"/api/users/{user_id}/activate", headers={"Authorization": f"Bearer {admin_token}"})

    for guess in ("", "password", "invited"):
        assert (await _login(client, "second@test.com", guess)).status_code in (401, 422)


@pytest.mark.asyncio
async def test_inviter_without_activate_grant_cannot_activate(
    client: AsyncClient, admin_token: str, admin_user, comp_bio_token: str, monkeypatch
):
    _smtp(monkeypatch, configured=False)
    user_id = (await _invite(client, admin_token, "second@test.com", admin_user._test_role_map["bench"])).json()["id"]

    resp = await client.post(f"/api/users/{user_id}/activate", headers={"Authorization": f"Bearer {comp_bio_token}"})

    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_invitation_token_never_appears_in_responses_or_audit(
    client: AsyncClient, admin_token: str, admin_user, session, monkeypatch
):
    links: list[str] = []
    monkeypatch.setattr(EmailService, "is_configured", staticmethod(lambda: True))

    def send(to, link, org) -> bool:
        links.append(link)
        return True

    monkeypatch.setattr(EmailService, "send_invitation", staticmethod(send))

    resp = await _invite(client, admin_token, "second@test.com", admin_user._test_role_map["bench"])
    await _resend(client, admin_token, resp.json()["id"])

    tokens = [link.split("token=", 1)[1] for link in links]
    assert tokens
    audits = (await session.execute(select(AuditLog))).scalars().all()
    for token in tokens:
        assert token not in resp.text
        assert all(token not in f"{a.details_json}{a.previous_value_json}" for a in audits)
