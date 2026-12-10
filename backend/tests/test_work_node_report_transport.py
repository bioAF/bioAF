"""The Work Node report carries sanitized transport evidence (dec-sec step 03).

A report read over the verified connection records the server's SSH version string and the negotiated cipher and
MAC, and each provider passes them through ``NodeReportResult.transport`` unchanged. No key, address or command
output is included. The key exchange itself is not exposed by AsyncSSH and is observed only by the transport probe.
"""

import asyncssh
import pytest

from app.adapters.work_nodes.node_ssh import (
    NodeReport,
    NodeTransport,
    generate_node_identity,
    read_node_report,
    report_command,
)
from tests.test_work_node_report_adapters import _ec2_instance, _ec2_report, _gce_instance, _gce_report
from unittest.mock import AsyncMock


class _Server(asyncssh.SSHServer):
    def __init__(self, authorized):
        self._authorized = authorized

    def begin_auth(self, username):
        return True

    def public_key_auth_supported(self):
        return True

    def validate_public_key(self, username, key):
        return username == "bioaf-sync" and key.export_public_key() == self._authorized.export_public_key()


@pytest.mark.asyncio
async def test_a_report_records_the_servers_version_cipher_and_mac():
    identity = generate_node_identity()

    async def handle(process):
        if process.command == report_command():
            process.stdout.write("bioaf-node-report 1\nssh_policy=applied\n")
        process.exit(0)

    server = await asyncssh.listen(
        "127.0.0.1",
        0,
        server_host_keys=[asyncssh.import_private_key(identity.host_private_key)],
        server_factory=lambda: _Server(asyncssh.import_public_key(identity.sync_public_key)),
        process_factory=handle,
        server_version="Fixture_1.0",
    )
    try:
        report = await read_node_report(
            "127.0.0.1",
            sync_private_key=identity.sync_private_key,
            host_public_key=identity.host_public_key,
            port=server.sockets[0].getsockname()[1],
            timeout=10,
        )
    finally:
        server.close()
    assert report.ssh_policy_status == "applied"
    assert report.transport is not None
    assert report.transport.server_version == "SSH-2.0-Fixture_1.0"
    assert report.transport.cipher
    assert report.transport.mac
    assert report.transport.as_dict() == {
        "server_version": "SSH-2.0-Fixture_1.0",
        "cipher": report.transport.cipher,
        "mac": report.transport.mac,
    }


def test_an_unsafe_server_version_string_is_dropped():
    transport = NodeTransport.from_extra(
        lambda name: {"server_version": "SSH-2.0-x\x1b[31m;rm", "send_cipher": "aes"}.get(name)
    )
    assert transport.server_version is None
    assert transport.cipher == "aes"
    assert transport.mac is None


_TRANSPORT = NodeTransport(server_version="SSH-2.0-OpenSSH_10.2p1", cipher="chacha20-poly1305@openssh.com", mac="")


@pytest.mark.asyncio
async def test_gce_passes_the_transport_evidence_through():
    read = AsyncMock(return_value=NodeReport(ssh_policy_status="applied", transport=_TRANSPORT))
    result, _, _ = await _gce_report(_gce_instance(), read=read, sync_route="public")
    assert result.outcome == "reported"
    assert result.transport == _TRANSPORT.as_dict()


@pytest.mark.asyncio
async def test_ec2_passes_the_transport_evidence_through():
    read = AsyncMock(return_value=NodeReport(ssh_policy_status="applied", transport=_TRANSPORT))
    result, _ = await _ec2_report(_ec2_instance(), read=read, sync_route="public")
    assert result.outcome == "reported"
    assert result.transport == _TRANSPORT.as_dict()


@pytest.mark.asyncio
async def test_a_report_without_transport_evidence_still_reports():
    result, _, _ = await _gce_report(
        _gce_instance(), read=AsyncMock(return_value=NodeReport(None)), sync_route="public"
    )
    assert result.outcome == "reported"
    assert result.transport is None


@pytest.mark.parametrize(
    "banner, kept",
    [
        ("SSH-2.0-OpenSSH_10.2p1 Ubuntu-2ubuntu3.8", "SSH-2.0-OpenSSH_10.2p1 Ubuntu-2ubuntu3.8"),
        ("SSH-2.0-OpenSSH_8.9p1 Ubuntu-3ubuntu0.13", "SSH-2.0-OpenSSH_8.9p1 Ubuntu-3ubuntu0.13"),
        ("SSH-2.0-AsyncSSH_2.24.2", "SSH-2.0-AsyncSSH_2.24.2"),
        ("SSH-2.0-x\x1b[31m", None),
        ("SSH-2.0-" + "a" * 300, None),
        ("SSH-1.99-old", None),
        ("SSH-2.0- ", None),
        (None, None),
    ],
)
def test_server_versions_keep_ordinary_banners_and_drop_unsafe_ones(banner, kept):
    from app.adapters.work_nodes.node_ssh import sanitize_server_version

    assert sanitize_server_version(banner) == kept


@pytest.mark.asyncio
async def test_connect_and_work_node_report_the_same_full_banner():
    """An Ubuntu-style banner (with a space) survives on both observation paths."""
    from app.cli import ssh_transport_probe as probe

    identity = generate_node_identity()

    async def handle(process):
        if process.command == report_command():
            process.stdout.write("bioaf-node-report 1\nssh_policy=applied\n")
        process.exit(0)

    server = await asyncssh.listen(
        "127.0.0.1",
        0,
        server_host_keys=[asyncssh.import_private_key(identity.host_private_key)],
        server_factory=lambda: _Server(asyncssh.import_public_key(identity.sync_public_key)),
        process_factory=handle,
        server_version="OpenSSH_10.2p1 Ubuntu-2ubuntu3.8",
    )
    port = server.sockets[0].getsockname()[1]
    try:
        report = await read_node_report(
            "127.0.0.1",
            sync_private_key=identity.sync_private_key,
            host_public_key=identity.host_public_key,
            port=port,
            timeout=10,
        )
        obs = await probe.observe_connection(
            "127.0.0.1",
            port=port,
            sync_private_key=identity.sync_private_key,
            host_public_key=identity.host_public_key,
            rekey=False,
            timeout=10,
        )
    finally:
        server.close()
    assert report.transport.server_version == "SSH-2.0-OpenSSH_10.2p1 Ubuntu-2ubuntu3.8"
    assert obs["server_version"] == "SSH-2.0-OpenSSH_10.2p1 Ubuntu-2ubuntu3.8"
