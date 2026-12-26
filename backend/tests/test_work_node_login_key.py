"""Plan 03B (D03-6 / D03-10): the user's bioAF Git key is also their Work Node login key.

Owner-only download, never replaced while a Work Node may still need it, generated before a launch
that needs it, and installed only into that user's own authorized_keys.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import asyncssh
from dataclasses import replace

import pytest

from tests.support.work_node_clouds import launch_facts_mock

from tests.support.work_node_clouds import adapter_double, reserve

from app.platform.work_node_journal import coerce_requests
import pytest_asyncio
from sqlalchemy import func, select, text

from app.models.audit_log import AuditLog
from app.models.notebook_session import ComputeSession
from app.services.session_credential_service import SessionCredentialService

REPLACE_REFUSAL = (
    "Finish and stop your current work nodes before replacing this key. You can download your current key again."
)


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def keyed_user(session, comp_bio_user):
    await SessionCredentialService.create_or_update(
        session,
        user_id=comp_bio_user.id,
        org_id=comp_bio_user.organization_id,
        email=comp_bio_user.email,
        password="pw",
    )
    cred = await SessionCredentialService.get_by_user_id(session, comp_bio_user.id)
    private, public = SessionCredentialService.generate_ssh_keypair(comp_bio_user.email)
    cred.ssh_private_key, cred.ssh_public_key = private, public
    await session.commit()
    return cred


def _node(user, status, **extra):
    return reserve(
        ComputeSession(
            user_id=user.id,
            organization_id=user.organization_id,
            session_type="ssh",
            resource_profile="custom",
            cpu_cores=2,
            memory_gb=4,
            status=status,
            **extra,
        )
    )


@pytest.mark.asyncio
async def test_the_key_download_keeps_the_documented_file_name(client, comp_bio_token, keyed_user):
    """A text/plain body makes Chromium save "bioaf_id_rsa.txt", which the Profile's mv command misses."""
    response = await client.get("/api/auth/me/ssh-key/private", headers=_bearer(comp_bio_token))
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == "application/octet-stream"
    assert response.headers["content-disposition"] == 'attachment; filename="bioaf_id_rsa"'


@pytest.mark.asyncio
async def test_the_owner_downloads_their_current_private_key_uncached_and_audited(
    client, session, comp_bio_token, comp_bio_user, keyed_user
):
    response = await client.get("/api/auth/me/ssh-key/private", headers=_bearer(comp_bio_token))
    assert response.status_code == 200
    assert response.text.strip() == keyed_user.ssh_private_key.strip()
    assert response.headers["cache-control"] == "no-store"
    assert "attachment" in response.headers["content-disposition"]
    audit = (
        await session.execute(
            select(AuditLog).where(AuditLog.action == "download_ssh_key", AuditLog.user_id == comp_bio_user.id)
        )
    ).scalar_one()
    assert audit.details_json["fingerprint"].startswith("SHA256:")
    assert "PRIVATE KEY" not in str(audit.details_json)


@pytest.mark.asyncio
async def test_download_without_a_key_is_404(client, comp_bio_token, comp_bio_user):
    response = await client.get("/api/auth/me/ssh-key/private", headers=_bearer(comp_bio_token))
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_another_user_or_an_admin_never_receives_someone_elses_key(client, admin_token, keyed_user):
    # The route is the caller's own key only; there is no user parameter to override.
    response = await client.get("/api/auth/me/ssh-key/private", headers=_bearer(admin_token))
    assert response.status_code == 404
    assert keyed_user.ssh_private_key not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending", "starting", "running", "stopping", "stop_failed"])
async def test_replacement_waits_for_work_nodes_that_may_need_the_key(
    client, session, comp_bio_token, comp_bio_user, keyed_user, status
):
    user_id = comp_bio_user.id
    session.add(_node(comp_bio_user, status, gce_instance_name="bioaf-worknode-1"))
    await session.commit()
    before = keyed_user.ssh_private_key
    response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == 409
    assert response.json()["detail"] == REPLACE_REFUSAL
    session.expire_all()
    cred = await SessionCredentialService.get_by_user_id(session, user_id)
    assert cred.ssh_private_key == before
    # The current key stays downloadable.
    download = await client.get("/api/auth/me/ssh-key/private", headers=_bearer(comp_bio_token))
    assert download.status_code == 200


@pytest.mark.asyncio
async def test_a_misleading_stopped_record_with_a_live_instance_still_blocks_replacement(
    client, session, comp_bio_token, comp_bio_user, keyed_user
):
    from app.services.work_node_readiness import ManagedInstance

    node = _node(comp_bio_user, "stopped", gce_instance_name="bioaf-worknode-2")
    session.add(node)
    await session.commit()
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(
        return_value=[ManagedInstance(name="bioaf-worknode-2", session_id=str(node.id))]
    )
    with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_an_unavailable_inventory_blocks_replacement(client, session, comp_bio_token, comp_bio_user, keyed_user):
    from app.services.work_node_readiness import InventoryUnavailable

    session.add(_node(comp_bio_user, "stopped", gce_instance_name="bioaf-worknode-3"))
    await session.commit()
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(side_effect=InventoryUnavailable("denied"))
    with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_replacement_succeeds_once_affected_nodes_are_confirmed_gone(
    client, session, comp_bio_token, comp_bio_user, keyed_user
):
    session.add(_node(comp_bio_user, "stopped", gce_instance_name="bioaf-worknode-4"))
    await session.commit()
    from app.platform.work_node_inventory import InstanceObservation

    before = keyed_user.ssh_public_key
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])
    # Review round 2: confirmed gone is the provider's answer for the exact instance, not an empty listing.
    adapter.observe_instance = AsyncMock(return_value=InstanceObservation(state="terminated", identity_matches=True))
    with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == 200
    assert response.json()["public_key"] != before
    assert "GitHub" in response.json()["message"]


@pytest.mark.asyncio
async def test_first_generation_never_needs_a_node_check(client, session, comp_bio_token, comp_bio_user):
    await SessionCredentialService.create_or_update(
        session,
        user_id=comp_bio_user.id,
        org_id=comp_bio_user.organization_id,
        email=comp_bio_user.email,
        password="pw",
    )
    session.add(_node(comp_bio_user, "running", gce_instance_name="bioaf-worknode-5"))
    await session.commit()
    response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == 200


def test_generated_keypair_is_a_matching_openssh_pair():
    private, public = SessionCredentialService.generate_ssh_keypair("a@b.c")
    key = asyncssh.import_private_key(private)
    assert public.startswith(key.export_public_key().decode().strip())
    assert public.endswith(" a@b.c")


@pytest.mark.asyncio
async def test_ensure_login_key_generates_only_when_missing(session, comp_bio_user):
    cred = await SessionCredentialService.create_or_update(
        session,
        user_id=comp_bio_user.id,
        org_id=comp_bio_user.organization_id,
        email=comp_bio_user.email,
        password="pw",
    )
    generated = await SessionCredentialService.ensure_login_key(session, cred, comp_bio_user.email)
    assert generated is True
    first = cred.ssh_public_key
    assert await SessionCredentialService.ensure_login_key(session, cred, comp_bio_user.email) is False
    assert cred.ssh_public_key == first


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["private_only", "public_only", "mismatched"])
async def test_ensure_login_key_refuses_partial_material_instead_of_replacing_it(session, comp_bio_user, broken):
    from app.exceptions import ValidationError

    cred = await SessionCredentialService.create_or_update(
        session,
        user_id=comp_bio_user.id,
        org_id=comp_bio_user.organization_id,
        email=comp_bio_user.email,
        password="pw",
    )
    private, public = SessionCredentialService.generate_ssh_keypair(comp_bio_user.email)
    if broken == "private_only":
        cred.ssh_private_key = private
    elif broken == "public_only":
        cred.ssh_public_key = public
    else:
        cred.ssh_private_key = private
        cred.ssh_public_key = SessionCredentialService.generate_ssh_keypair(comp_bio_user.email)[1]
    with pytest.raises(ValidationError):
        await SessionCredentialService.ensure_login_key(session, cred, comp_bio_user.email)


@pytest.mark.parametrize("builder", ["gce", "ec2"])
def test_the_users_public_key_goes_only_into_their_own_authorized_keys(builder):
    from app.adapters.work_nodes.ec2 import _build_ec2_startup_script
    from app.adapters.work_nodes.gce import _build_startup_script

    build = _build_startup_script if builder == "gce" else _build_ec2_startup_script
    script = build(
        {
            "session_id": 7,
            "session_credentials": {"username": "sci", "password_hash": "$2b$x"},
            "ssh_private_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nk\n",
            "ssh_public_key": "ssh-rsa AAAAuser sci@lab.org",
            "login_public_key": "ssh-rsa AAAAuser sci@lab.org",
        }
    )
    assert "ssh-rsa AAAAuser sci@lab.org" in script
    lines = script.splitlines()
    write = next(i for i, ln in enumerate(lines) if "/home/sci/.ssh/authorized_keys" in ln and ">" in ln)
    assert "AAAAuser" in lines[write] or "AAAAuser" in lines[write + 1]
    assert "chmod 600 /home/sci/.ssh/authorized_keys" in script
    assert "chmod 700 /home/sci/.ssh" in script
    assert "chown -R sci:sci /home/sci/.ssh" in script


@pytest.mark.asyncio
async def test_launch_records_the_login_key_fingerprint(client, session, comp_bio_token, comp_bio_user, keyed_user):
    from tests.test_work_nodes import seed_environment  # noqa: F401
    from app.models.environment import Environment
    from app.models.environment_version import EnvironmentVersion

    env = Environment(
        name="E",
        organization_id=comp_bio_user.organization_id,
        created_by_user_id=comp_bio_user.id,
        environment_type="work_node",
    )
    session.add(env)
    await session.flush()
    version = EnvironmentVersion(
        environment_id=env.id,
        version_number=1,
        status="ready",
        definition_format="conda",
        definition_content="name: t\n",
        image_uri="img",
        created_by_user_id=comp_bio_user.id,
    )
    session.add(version)
    from sqlalchemy import text

    await session.execute(
        text(
            "INSERT INTO platform_config (key, value) VALUES ('compute_deployed', 'true') ON CONFLICT (key) DO NOTHING"
        )
    )
    await session.commit()
    from app.adapters.models import ServiceState, VmInfo

    adapter = adapter_double()
    adapter.launch_vm = AsyncMock(
        return_value=VmInfo(instance_name="bioaf-worknode-x", zone="z", status=ServiceState.STARTING)
    )
    with patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        response = await client.post(
            "/api/v1/work-nodes/sessions",
            json={"environment_version_id": version.id, "machine_type": "n2-standard-4"},
            headers=_bearer(comp_bio_token),
        )
    assert response.status_code == 200, response.text
    spec = adapter.launch_vm.call_args.args[0]
    assert spec["login_public_key"] == keyed_user.ssh_public_key
    row = (await session.execute(select(ComputeSession).where(ComputeSession.id == response.json()["id"]))).scalar_one()
    assert row.login_key_fingerprint and row.login_key_fingerprint.startswith("SHA256:")
    assert (await session.execute(select(func.count()).select_from(ComputeSession))).scalar_one() == 1
    assert datetime.now(timezone.utc)  # keeps imports used


@pytest.mark.asyncio
async def test_a_failed_launch_without_a_recorded_instance_is_checked_before_replacement(
    client, session, comp_bio_token, comp_bio_user, keyed_user
):
    """A launch attempt can have created a VM even when its result was never recorded. Owner-approved
    (2026-11-24, review 3 item 4): only its settled outcome (no VM made) lets the key change."""
    from app.platform.work_node_inventory import LaunchOutcome
    from app.services.work_node_service import launch_runner

    requests = [{"key": "us-central1-b", "zone": "us-central1-b", "project": "proj", "state": "requested"}]
    node = _node(
        comp_bio_user,
        "failed",
        launch_attempt_id="attempt-9",
        provider_metadata={"launch_journal": {"runner": launch_runner(), "requests": requests}},
    )
    session.add(node)
    await session.commit()
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])

    async def generate(state):
        adapter.launch_facts = launch_facts_mock(LaunchOutcome(state))
        with (
            patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter),
            patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        ):
            return await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))

    assert (await generate("unknown")).status_code == 409
    assert (await generate("created")).status_code == 409
    # Exactly the recorded requests; one recorded without a send time carries the session's creation (plan 4.6).
    sent = [r.sent_at for r in adapter.launch_facts.await_args.args[0]]
    assert [replace(r, sent_at=None) for r in adapter.launch_facts.await_args.args[0]] == [
        replace(r, sent_at=None) for r in coerce_requests(requests)
    ]
    assert all(sent) and all(r.sent_at in (None, t) for r, t in zip(coerce_requests(requests), sent))
    assert (await generate("none")).status_code == 200


# -- Review round 2: an empty listing is not proof; the exact instance is read ---------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "observed,code",
    [
        ({"state": "running"}, 409),
        ({"state": "unknown"}, 409),
        ({"state": "absent", "absence_proven": False}, 409),
        ({"state": "terminated", "identity_matches": True}, 200),
        ({"state": "terminated"}, 409),  # another VM under the name: never proof
        ({"state": "absent", "absence_proven": True}, 200),
    ],
)
async def test_replacement_needs_the_exact_instance_proved_gone_not_only_an_empty_listing(
    client, session, comp_bio_token, comp_bio_user, keyed_user, observed, code
):
    from app.platform.work_node_inventory import InstanceObservation

    session.add(_node(comp_bio_user, "stopped", gce_instance_name="bioaf-worknode-5", provider_instance_id="i-5"))
    await session.commit()
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])  # lists lag: an empty page proves nothing alone
    adapter.observe_instance = AsyncMock(return_value=InstanceObservation(**observed))
    with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == code
    assert adapter.observe_instance.await_count == 1


@pytest.mark.asyncio
async def test_replacement_accepts_the_release_proof_a_stop_recorded_without_asking_again(
    client, session, comp_bio_token, comp_bio_user, keyed_user
):
    """Review round 3: Stop and key replacement share one judgment; a recorded proof stands for both."""
    from app.platform.work_node_inventory import InstanceObservation, binding_of, release_proof

    node = _node(comp_bio_user, "stopped", gce_instance_name="i-6", provider_instance_id="i-6")
    # The proof exactly as a Stop records it (``release_proof``).
    proof = release_proof(
        binding_of(node), InstanceObservation(state="terminated", identity_matches=True), at="2026-12-22T00:00:00+00:00"
    )
    node.provider_metadata = {"stop": {"gone": proof}}
    session.add(node)
    await session.commit()
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])
    adapter.observe_instance = AsyncMock(return_value=InstanceObservation(state="absent", absence_proven=False))
    with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == 200
    adapter.observe_instance.assert_not_awaited()


@pytest.mark.asyncio
async def test_key_replacement_works_after_a_simulated_stop(client, session, comp_bio_token, comp_bio_user, keyed_user):
    """Review round 5: a simulated Stop records the release proof key replacement relies on."""
    from app.database import async_session_factory
    from app.services.work_node_stop import StopClaim, release

    node = _node(comp_bio_user, "stopping", gce_instance_name="local-vm", provider_instance_id="local-vm")
    node.provider_metadata = {
        "launch_journal": {"version": 2, "requests": [], "target": {"provider": "gce", "simulated": True}}
    }
    node.stop_claimed_at = datetime.now(timezone.utc)
    session.add(reserve(node))
    await session.commit()
    local = MagicMock()
    local.is_local = True
    claim = StopClaim(async_session_factory, node.id, node.organization_id, held=node.stop_claimed_at)
    result = await release(
        node, adapter=local, storage=MagicMock(build_uri=lambda b, k: f"gs://{b}/{k}"), working_bucket="w", claim=claim
    )
    assert result.stop_failure is None
    await session.execute(text("UPDATE compute_sessions SET status = 'stopped' WHERE id = :id"), {"id": node.id})
    await session.commit()
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])
    adapter.observe_instance = AsyncMock(side_effect=AssertionError("asked the provider"))
    with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_key_replacement_reads_the_provider_with_no_credential_lock_held(
    client, session, comp_bio_token, comp_bio_user, keyed_user
):
    """Review round 5: no database lock spans the inventory; the decision is rechecked under the lock."""
    from app.database import async_session_factory
    from app.platform.work_node_inventory import InstanceObservation

    session.add(_node(comp_bio_user, "stopped", gce_instance_name="i-8", provider_instance_id="i-8"))
    await session.commit()
    unlocked = []

    async def inventory():
        async with async_session_factory() as other:
            await other.execute(
                text("SELECT id FROM session_credentials WHERE user_id = :u FOR UPDATE NOWAIT"), {"u": comp_bio_user.id}
            )
            unlocked.append(True)
            await other.rollback()
        return []

    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(side_effect=inventory)
    adapter.observe_instance = AsyncMock(return_value=InstanceObservation(state="terminated", identity_matches=True))
    with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == 200 and unlocked


@pytest.mark.asyncio
async def test_a_launch_committed_during_the_provider_check_refuses_the_replacement(
    client, session, comp_bio_token, comp_bio_user, keyed_user
):
    """Review round 6: the snapshot is taken before the provider is read and compared under the lock."""
    from app.database import async_session_factory
    from app.platform.work_node_inventory import InstanceObservation

    session.add(_node(comp_bio_user, "stopped", gce_instance_name="i-9", provider_instance_id="i-9"))
    await session.commit()

    async def inventory_while_a_launch_commits():
        async with async_session_factory() as other:
            other.add(_node(comp_bio_user, "starting"))
            await other.commit()
        return []

    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(side_effect=inventory_while_a_launch_commits)
    adapter.observe_instance = AsyncMock(return_value=InstanceObservation(state="terminated", identity_matches=True))
    before = keyed_user.ssh_public_key
    with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == 409
    await session.refresh(keyed_user)
    assert keyed_user.ssh_public_key == before


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [None, "running", "simulated", "terminated"])
async def test_replacement_never_trusts_an_invalid_recorded_release(
    client, session, comp_bio_token, comp_bio_user, keyed_user, state
):
    """Round 8 item 2: key replacement reads a recorded proof through the same check a Stop does; an invalid
    one (no state, a live state, simulated for a real VM, terminated without identity evidence) asks again."""
    from app.platform.work_node_inventory import InstanceObservation

    record = {"vm": "i-6", "at": "2026-12-22T00:00:00+00:00", **({"state": state} if state else {})}
    session.add(
        _node(
            comp_bio_user,
            "stopped",
            gce_instance_name="i-6",
            provider_instance_id="i-6",
            provider_metadata={"stop": {"gone": record}},
        )
    )
    await session.commit()
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])
    adapter.observe_instance = AsyncMock(return_value=InstanceObservation(state="running", identity_matches=True))
    with patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == 409
    adapter.observe_instance.assert_awaited()


@pytest.mark.asyncio
async def test_replacement_never_settles_a_launch_while_another_read_is_in_flight(
    client, session, comp_bio_token, comp_bio_user, keyed_user
):
    """Round 8: key replacement settles an unbound launch only as the launch's one in-flight read; another
    read in flight leaves it unknown, and the key is kept."""
    from datetime import datetime, timedelta, timezone

    until = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
    session.add(
        _node(
            comp_bio_user,
            "failed",
            launch_attempt_id="attempt-1",
            provider_metadata={
                "launch_journal": {
                    "version": 2,
                    "runner": {"process": "gone"},
                    "requests": [{"key": "z", "state": "requested", "zone": "z"}],
                },
                "settlement_read": {"token": "someone", "until": until},
            },
        )
    )
    await session.commit()
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])
    adapter.launch_facts = launch_facts_mock(side_effect=AssertionError("a second read"))
    with (
        patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False),
    ):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == 409
    adapter.launch_facts.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refused_replacement_never_rewrites_a_legacy_launch_journal(
    client, session, comp_bio_token, comp_bio_user, keyed_user
):
    """Round 9 item 5: key replacement is a read-only safety check; coordinating its settlement read never
    rewrites launch evidence (a version 1 journal stays exactly as recorded)."""
    from sqlalchemy import select

    from app.models.notebook_session import ComputeSession
    from app.platform.work_node_inventory import LaunchOutcome

    legacy = {
        "requests": [{"key": "z", "state": "requested", "zone": "z", "project": "p"}],
        "runner": {"process": "gone"},
    }
    node = _node(comp_bio_user, "failed", launch_attempt_id="attempt-1", provider_metadata={"launch_journal": legacy})
    session.add(node)
    await session.commit()
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])
    adapter.launch_facts = launch_facts_mock(LaunchOutcome("unknown"))
    with (
        patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False),
    ):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    assert response.status_code == 409
    from app.database import async_session_factory

    async with async_session_factory() as db:
        stored = (await db.execute(select(ComputeSession).where(ComputeSession.id == node.id))).scalar_one()
    metadata = stored.provider_metadata or {}
    assert metadata["launch_journal"] == legacy
    assert "settlement_read" not in metadata


@pytest.mark.asyncio
async def test_a_request_answered_created_during_the_provider_check_refuses_the_replacement(
    client, session, comp_bio_token, comp_bio_user, keyed_user
):
    """Round 14 item 4: the replacement decision compares, under the credential lock, the same complete evidence
    settlement decides on: an unresolved request recorded `created` while the provider was read is a change,
    and the key is kept."""
    from app.database import async_session_factory
    from app.platform.work_node_inventory import LaunchOutcome

    node = _node(
        comp_bio_user,
        "failed",
        launch_attempt_id="attempt-1",
        provider_metadata={
            "launch_journal": {
                "version": 2,
                "runner": {"process": "gone"},
                "requests": [{"key": "z", "state": "requested", "zone": "z"}],
            }
        },
    )
    session.add(node)
    await session.commit()

    async def settle_while_the_request_is_answered(*args, **kwargs):
        async with async_session_factory() as other:
            await other.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(jsonb_set(provider_metadata, "
                    "'{launch_journal,requests,0,state}', '\"created\"'), '{launch_journal,requests,0,instance_id}', "
                    "'\"i-made\"') WHERE id = :id"
                ),
                {"id": node.id},
            )
            await other.commit()
        return LaunchOutcome("none")

    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])
    adapter.launch_facts = launch_facts_mock(side_effect=settle_while_the_request_is_answered)
    before = keyed_user.ssh_public_key
    with (
        patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False),
    ):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    adapter.launch_facts.assert_awaited()
    assert response.status_code == 409
    await session.refresh(keyed_user)
    assert keyed_user.ssh_public_key == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "which",
    [
        "unchanged",
        "reservation",
        "runner",
        "no_target",
        "no_version",
        "no_journal",
        "allocation_removed",
        "allocation_changed",
        "no_attempt",
        "bad_time",
    ],
)
async def test_an_unsent_launch_lets_the_key_change_only_while_its_contract_holds(
    client, session, comp_bio_token, comp_bio_user, keyed_user, which
):
    """Round 15 item 4: a launch that never sent settles to "no VM", which lets the key change, only while its
    recorded contract holds. A conflicting reservation, sender record, target or version is unresolved: 409,
    and the key is kept (the unchanged launch is replaced, so the path is real)."""
    node = _node(
        comp_bio_user,
        "failed",
        launch_attempt_id="attempt-1",
        sync_route="public",
        provider_metadata={
            "allocation": {"native_type": "m5.xlarge"},
            "launch_journal": {
                "version": 2,
                "runner": {"process": "gone"},
                "requests": [],
                "target": {"provider": "ec2"},
                "reserved_at": "2026-12-24T00:00:00+00:00",
            },
        },
    )
    session.add(node)
    await session.commit()
    change = {
        "unchanged": None,
        "reservation": "jsonb_set(provider_metadata, '{launch_journal,reservation,route}', '\"elsewhere\"')",
        "runner": "jsonb_set(provider_metadata, '{launch_journal,runner}', '{\"process\": \"another\"}')",
        "no_target": "provider_metadata #- '{launch_journal,target}'",
        "no_version": "provider_metadata #- '{launch_journal,version}'",
        "no_journal": "provider_metadata #- '{launch_journal}'",
        "allocation_removed": "provider_metadata #- '{allocation}'",
        "allocation_changed": "jsonb_set(provider_metadata, '{allocation,native_type}', '\"another\"')",
        "no_attempt": "provider_metadata",
        "bad_time": "jsonb_set(provider_metadata, '{launch_journal,reserved_at}', '\"not a time\"')",
    }[which]
    if change:
        attempt = ", launch_attempt_id = NULL" if which == "no_attempt" else ""
        await session.execute(
            text(f"UPDATE compute_sessions SET provider_metadata = {change}{attempt} WHERE id = :id"), {"id": node.id}
        )
        await session.commit()
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])
    before = keyed_user.ssh_public_key
    with (
        patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False),
    ):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    await session.refresh(keyed_user)
    if which == "unchanged":
        assert response.status_code == 200, response.text
        assert keyed_user.ssh_public_key != before
    else:
        assert response.status_code == 409, response.text
        assert keyed_user.ssh_public_key == before


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [None, "attempt-1"], ids=["no_attempt", "attempt"])
async def test_a_stopped_row_keeping_only_its_vms_immutable_id_keeps_the_key(
    client, session, comp_bio_token, comp_bio_user, keyed_user, attempt
):
    """Round 16 item 1: the same unresolved-evidence decision the Stop makes: a row with its VM's immutable ID but
    not the name it was bound with may still have a VM using the key, so the key is kept (409)."""
    node = _node(
        comp_bio_user,
        "stopped",
        launch_attempt_id=attempt,
        provider_instance_id="i-0123456789abcdef0",
        provider_metadata={
            "launch_journal": {
                "version": 2,
                "runner": {"process": "gone"},
                "requests": [{"key": "k", "state": "created", "zone": "z", "instance_id": "i-0123456789abcdef0"}],
                "target": {"provider": "ec2"},
            }
        },
    )
    session.add(node)
    await session.commit()
    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])
    before = keyed_user.ssh_public_key
    with (
        patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False),
    ):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    await session.refresh(keyed_user)
    assert response.status_code == 409, response.text
    assert keyed_user.ssh_public_key == before


@pytest.mark.asyncio
async def test_an_allocation_changed_during_the_provider_check_refuses_the_replacement(
    client, session, comp_bio_token, comp_bio_user, keyed_user
):
    """Round 17 item 2: the requested allocation is part of the complete evidence the replacement decision
    compares under the credential lock: changed while the provider was read, the key is kept (409)."""
    from app.database import async_session_factory
    from app.platform.work_node_inventory import LaunchOutcome

    node = _node(
        comp_bio_user,
        "failed",
        launch_attempt_id="attempt-1",
        sync_route="public",
        provider_metadata={
            "allocation": {"native_type": "m5.xlarge"},
            "launch_journal": {
                "version": 2,
                "runner": {"process": "gone"},
                "requests": [{"key": "z", "state": "requested", "zone": "z"}],
                "target": {"provider": "ec2"},
            },
        },
    )
    session.add(node)
    await session.commit()

    async def settle_while_the_allocation_changes(*args, **kwargs):
        async with async_session_factory() as other:
            await other.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                    "'{allocation,native_type}', '\"m5.24xlarge\"') WHERE id = :id"
                ),
                {"id": node.id},
            )
            await other.commit()
        return LaunchOutcome("none")

    adapter = adapter_double()
    adapter.inventory_instances = AsyncMock(return_value=[])
    adapter.launch_facts = launch_facts_mock(side_effect=settle_while_the_allocation_changes)
    before = keyed_user.ssh_public_key
    with (
        patch("app.services.session_credential_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter),
        patch("app.services.work_node_lifecycle.runner_may_still_run", return_value=False),
    ):
        response = await client.post("/api/auth/me/ssh-key/generate", headers=_bearer(comp_bio_token))
    adapter.launch_facts.assert_awaited()
    assert response.status_code == 409
    await session.refresh(keyed_user)
    assert keyed_user.ssh_public_key == before
