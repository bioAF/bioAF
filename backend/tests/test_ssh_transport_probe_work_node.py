"""The transport probe's ``work-node`` mode observes the product's own liveness report for one session.

The provider adapter is stood in for at ``report_vm``, which runs the real ``read_node_report`` exchange against
an in-process AsyncSSH server holding the session's recorded host key. The session lookup is scoped to the
organization.
"""

import asyncssh
import pytest
import pytest_asyncio

from app.adapters.models import NodeReportResult
from app.adapters.work_nodes.node_ssh import (
    REPORT_REPORTED,
    generate_node_identity,
    read_node_report,
    report_command,
    report_error_outcome,
)
from app.cli import ssh_transport_probe as probe
from app.models.notebook_session import ComputeSession


def _factory():
    from app.database import async_session_factory

    return async_session_factory


class _Server(asyncssh.SSHServer):
    def __init__(self, authorized):
        self._authorized = authorized

    def begin_auth(self, username):
        return True

    def public_key_auth_supported(self):
        return True

    def validate_public_key(self, username, key):
        return username == "bioaf-sync" and key.export_public_key() == self._authorized.export_public_key()


async def _report_server(identity, kex_algs=()):
    async def handle(process):
        if process.command == report_command():
            process.stdout.write("bioaf-node-report 1\nssh_policy=applied\n")
        process.exit(0)

    options = {"kex_algs": list(kex_algs)} if kex_algs else {}
    server = await asyncssh.listen(
        "127.0.0.1",
        0,
        server_host_keys=[asyncssh.import_private_key(identity.host_private_key)],
        server_factory=lambda: _Server(asyncssh.import_public_key(identity.sync_public_key)),
        process_factory=handle,
        **options,
    )
    return server, server.sockets[0].getsockname()[1]


class _Adapter:
    """Stands in for the provider lookup only; the SSH exchange is the product's."""

    def __init__(self, port):
        self.port = port
        self.calls = []

    async def report_vm(self, instance_name, zone, **kwargs):
        self.calls.append((instance_name, kwargs["session_id"]))
        try:
            await read_node_report(
                "127.0.0.1",
                sync_private_key=kwargs["sync_private_key"],
                host_public_key=kwargs["host_public_key"],
                port=self.port,
                timeout=kwargs["timeout"],
            )
        except Exception as exc:
            return NodeReportResult(outcome=report_error_outcome(exc))
        return NodeReportResult(outcome=REPORT_REPORTED, ssh_policy_status="applied")


@pytest_asyncio.fixture
async def node_with_identity(session, comp_bio_user):
    identity = generate_node_identity()
    node = ComputeSession(
        user_id=comp_bio_user.id,
        organization_id=comp_bio_user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        machine_type="n2-standard-4",
        cpu_cores=4,
        memory_gb=16,
        status="running",
        gce_instance_name="bioaf-worknode-probe",
        gce_zone="us-central1-b",
        gce_project_id="proj",
        provider_instance_id="555",
        launch_attempt_id="attempt-1",
        sync_private_key=identity.sync_private_key,
        host_public_key=identity.host_public_key,
        node_trust_version=1,
        sync_route="private-v1",
    )
    session.add(node)
    await session.commit()
    return node, identity


@pytest.mark.asyncio
async def test_work_node_report_is_observed_as_hybrid(node_with_identity):
    node, identity = node_with_identity
    server, port = await _report_server(identity)
    adapter = _Adapter(port)
    try:
        obs = await probe.observe_work_node(
            node.organization_id, node.id, timeout=10, factory=_factory(), adapter=adapter
        )
    finally:
        server.close()
    assert adapter.calls == [("bioaf-worknode-probe", node.id)]
    assert obs["report"] == "reported"
    assert obs["status"] == "hybrid_observed"
    assert obs["exchanges"] == ["mlkem768x25519-sha256"]
    assert obs["error"] is None
    assert obs["host_key_sha256"].startswith("SHA256:")


@pytest.mark.asyncio
async def test_an_old_classical_node_is_observed_as_classical(node_with_identity):
    node, identity = node_with_identity
    server, port = await _report_server(identity, kex_algs=["curve25519-sha256"])
    try:
        obs = await probe.observe_work_node(
            node.organization_id, node.id, timeout=10, factory=_factory(), adapter=_Adapter(port)
        )
    finally:
        server.close()
    assert obs["report"] == "reported"
    assert obs["status"] == "classical_observed"
    assert obs["exchanges"] == ["curve25519-sha256"]


@pytest.mark.asyncio
async def test_another_organizations_session_is_not_found(node_with_identity):
    node, _ = node_with_identity
    adapter = _Adapter(9)
    obs = await probe.observe_work_node(
        node.organization_id + 1000, node.id, timeout=5, factory=_factory(), adapter=adapter
    )
    assert obs["error"] == "session_not_found"
    assert adapter.calls == []


@pytest.mark.asyncio
async def test_a_failed_report_is_not_an_observation(node_with_identity):
    node, _ = node_with_identity
    other = generate_node_identity()
    # A server holding a different host key: the product refuses it, and nothing is reported as observed.
    server, port = await _report_server(other)
    try:
        obs = await probe.observe_work_node(
            node.organization_id, node.id, timeout=10, factory=_factory(), adapter=_Adapter(port)
        )
    finally:
        server.close()
    assert obs["report"] == "untrusted"
    assert obs["error"] == "untrusted"
    assert obs["exchanges"] == []
    assert obs["status"] == "failed"
