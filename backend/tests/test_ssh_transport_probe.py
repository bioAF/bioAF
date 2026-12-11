"""SSH transport observation for the backend's own AsyncSSH (dec-sec step 03).

The probe connects exactly as the backend connects to a Work Node (``node_ssh``: ``bioaf-sync``, the recorded host
key and nothing else) and reports the key exchange the library actually ran, per exchange, without key material.
These run a real AsyncSSH server in-process; the server's offered key exchanges decide what can be negotiated.
"""

import asyncio
import json
import logging

import asyncssh
import pytest

from app.adapters.work_nodes.node_ssh import generate_node_identity
from app.platform import ssh_transport
from app.cli import ssh_transport_probe as probe


class _Server(asyncssh.SSHServer):
    def __init__(self, authorized):
        self._authorized = authorized

    def begin_auth(self, username):
        return True

    def public_key_auth_supported(self):
        return True

    def validate_public_key(self, username, key):
        return username == "bioaf-sync" and key.export_public_key() == self._authorized.export_public_key()


async def _handle(process):
    # The probe's fixed commands: a no-op, or discarding a bounded upload that drives a rekey.
    if process.command == "cat > /dev/null":
        while await process.stdin.read(65536):
            pass
    process.exit(0)


async def _serve(identity, *, kex_algs=(), authorized_public=None):
    options = {"kex_algs": list(kex_algs)} if kex_algs else {}
    authorized = asyncssh.import_public_key(authorized_public or identity.sync_public_key)
    server = await asyncssh.listen(
        "127.0.0.1",
        0,
        server_host_keys=[asyncssh.import_private_key(identity.host_private_key)],
        server_factory=lambda: _Server(authorized),
        process_factory=_handle,
        **options,
    )
    return server, server.sockets[0].getsockname()[1]


async def _observe(identity, port, *, host_public_key=None, rekey=False, timeout=10):
    return await probe.observe_connection(
        "127.0.0.1",
        port=port,
        sync_private_key=identity.sync_private_key,
        host_public_key=host_public_key or identity.host_public_key,
        rekey=rekey,
        timeout=timeout,
    )


def test_capability_reports_ml_kem_from_the_loaded_library():
    cap = ssh_transport.capability()
    assert cap["asyncssh"] == asyncssh.__version__
    assert cap["cryptography"]
    assert cap["crypto_library"].startswith("OpenSSL ")
    assert cap["mlkem_available"] is True
    assert cap["status"] == "hybrid_capable"
    assert cap["default_kex"][0:1] != []
    # The first non-GSS default is the hybrid group: ML-KEM is preferred before every classical group.
    first = next(alg for alg in cap["default_kex"] if not alg.startswith("gss-"))
    assert first == "mlkem768x25519-sha256"
    assert "mlkem768x25519-sha256" in cap["hybrid_kex"]
    # Optional SNTRUP is reported separately from the required ML-KEM.
    assert isinstance(cap["sntrup_available"], bool)


def test_capability_without_ml_kem_is_not_hybrid(monkeypatch):
    monkeypatch.setattr(ssh_transport, "_mlkem_available", lambda: False)
    monkeypatch.setattr(ssh_transport, "_default_kex", lambda: ["curve25519-sha256", "ecdh-sha2-nistp256"])
    cap = ssh_transport.capability()
    assert cap["mlkem_available"] is False
    assert cap["status"] == "hybrid_unavailable"
    assert cap["hybrid_kex"] == []


@pytest.mark.parametrize(
    "name,kind",
    [
        ("mlkem768x25519-sha256", "hybrid"),
        ("sntrup761x25519-sha512@openssh.com", "hybrid"),
        ("curve25519-sha256", "classical"),
        ("diffie-hellman-group14-sha256", "classical"),
        ("something-new", "unknown"),
    ],
)
def test_key_exchange_classification(name, kind):
    assert ssh_transport.classify_kex(name) == kind


@pytest.mark.asyncio
async def test_default_server_negotiates_ml_kem_with_verified_identity():
    identity = generate_node_identity()
    server, port = await _serve(identity)
    try:
        obs = await _observe(identity, port)
    finally:
        server.close()
    assert obs["status"] == "hybrid_observed"
    assert obs["exchanges"] == ["mlkem768x25519-sha256"]
    assert obs["trust"] == "verified"
    assert obs["authenticated"] is True
    assert obs["user"] == "bioaf-sync"
    assert obs["cipher"]
    assert obs["server_version"].startswith("SSH-2.0-AsyncSSH")
    assert obs["error"] is None


@pytest.mark.asyncio
async def test_rekey_is_observed_as_a_second_exchange():
    identity = generate_node_identity()
    server, port = await _serve(identity)
    try:
        obs = await _observe(identity, port, rekey=True)
    finally:
        server.close()
    assert obs["status"] == "hybrid_observed"
    assert len(obs["exchanges"]) >= 2
    assert set(obs["exchanges"]) == {"mlkem768x25519-sha256"}
    assert obs["rekeyed"] is True


@pytest.mark.asyncio
async def test_classical_only_server_is_observed_as_classical():
    identity = generate_node_identity()
    server, port = await _serve(identity, kex_algs=["curve25519-sha256"])
    try:
        obs = await _observe(identity, port)
    finally:
        server.close()
    assert obs["status"] == "classical_observed"
    assert obs["exchanges"] == ["curve25519-sha256"]


@pytest.mark.asyncio
async def test_no_common_key_exchange_fails_without_weakening():
    identity = generate_node_identity()
    # Not in the client's default list, so there is no common group.
    server, port = await _serve(identity, kex_algs=["diffie-hellman-group1-sha1"])
    try:
        obs = await _observe(identity, port)
    finally:
        server.close()
    assert obs["status"] == "failed"
    assert obs["error"] == "key_exchange_failed"
    assert obs["exchanges"] == []
    assert obs["authenticated"] is False


@pytest.mark.asyncio
async def test_wrong_host_key_is_rejected_and_reports_no_exchange():
    identity = generate_node_identity()
    other = generate_node_identity()
    server, port = await _serve(identity)
    try:
        obs = await _observe(identity, port, host_public_key=other.host_public_key)
    finally:
        server.close()
    assert obs["status"] == "failed"
    assert obs["error"] == "host_key_rejected"
    assert obs["trust"] == "failed"
    assert obs["exchanges"] == []


@pytest.mark.asyncio
async def test_refused_sync_key_is_an_authentication_failure():
    identity = generate_node_identity()
    server, port = await _serve(identity, authorized_public=generate_node_identity().sync_public_key)
    try:
        obs = await _observe(identity, port)
    finally:
        server.close()
    assert obs["error"] == "authentication_failed"
    assert obs["authenticated"] is False
    assert obs["exchanges"] == []


@pytest.mark.asyncio
async def test_silent_peer_times_out_within_the_deadline():
    async def silent(reader, writer):
        await asyncio.sleep(30)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    identity = generate_node_identity()
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        obs = await _observe(identity, port, timeout=2)
    finally:
        server.close()
    assert obs["error"] == "timeout"
    assert loop.time() - started < 6


@pytest.mark.asyncio
async def test_oversized_garbage_from_the_peer_is_a_protocol_failure():
    async def garbage(reader, writer):
        writer.write(b"X" * 300_000)
        await writer.drain()
        await asyncio.sleep(5)

    server = await asyncio.start_server(garbage, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    identity = generate_node_identity()
    try:
        obs = await _observe(identity, port, timeout=5)
    finally:
        server.close()
    assert obs["status"] == "failed"
    assert obs["error"] in {"protocol_error", "connection_lost"}


@pytest.mark.asyncio
async def test_missing_credential_refuses_before_connecting():
    obs = await probe.observe_connection(
        "127.0.0.1", port=9, sync_private_key=None, host_public_key=None, rekey=False, timeout=2
    )
    assert obs["error"] == "credential_unavailable"


@pytest.mark.asyncio
async def test_unrecognized_debug_output_never_claims_hybrid(monkeypatch):
    identity = generate_node_identity()
    server, port = await _serve(identity)
    monkeypatch.setattr(ssh_transport, "KEX_LOG_MESSAGE", "this text is never logged %s")
    try:
        obs = await _observe(identity, port)
    finally:
        server.close()
    assert obs["status"] == "kex_unobserved"
    assert obs["exchanges"] == []


@pytest.mark.asyncio
async def test_observer_restores_library_logging():
    asyncssh_logger = logging.getLogger("asyncssh")
    level_before = asyncssh_logger.level
    handlers_before = list(asyncssh_logger.handlers)
    identity = generate_node_identity()
    server, port = await _serve(identity)
    try:
        await _observe(identity, port)
    finally:
        server.close()
    assert asyncssh_logger.level == level_before
    assert asyncssh_logger.handlers == handlers_before


@pytest.mark.asyncio
async def test_output_carries_no_key_material():
    identity = generate_node_identity()
    server, port = await _serve(identity)
    try:
        obs = await _observe(identity, port)
    finally:
        server.close()
    text = json.dumps(obs)
    assert "PRIVATE KEY" not in text
    assert identity.sync_public_key.split()[1] not in text
    assert identity.host_public_key.split()[1] not in text
    assert obs["host_key_sha256"].startswith("SHA256:")


def test_cli_capability_prints_json(capsys):
    assert probe.main(["capability"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema"] == "bioaf-ssh-transport/1"
    assert out["capability"]["status"] == "hybrid_capable"


def test_cli_output_carries_its_generation_time(capsys):
    # Acceptance evaluation (scripts/security/transport_acceptance.py) refuses a report it cannot place in its run.
    import datetime

    probe.main(["capability"])
    out = json.loads(capsys.readouterr().out)
    at = datetime.datetime.fromisoformat(out["generated_at"].replace("Z", "+00:00"))
    assert abs((datetime.datetime.now(datetime.timezone.utc) - at).total_seconds()) < 60


def test_cli_connect_rejects_unreadable_key_files(tmp_path, capsys):
    status = probe.main(
        ["connect", "--target", "127.0.0.1:22", "--sync-key", str(tmp_path / "no"), "--host-key", str(tmp_path / "no")]
    )
    assert status == 2
    assert "PRIVATE" not in capsys.readouterr().err


def test_cli_connect_rejects_a_bad_target(tmp_path):
    key = tmp_path / "k"
    key.write_text("x")
    assert probe.main(["connect", "--target", "not a host", "--sync-key", str(key), "--host-key", str(key)]) == 2
