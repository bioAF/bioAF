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


class _TransportAdapter(_Adapter):
    """As _Adapter, passing the report's transport evidence through as the providers do."""

    async def report_vm(self, instance_name, zone, **kwargs):
        self.calls.append((instance_name, kwargs["session_id"]))
        try:
            report = await read_node_report(
                "127.0.0.1",
                sync_private_key=kwargs["sync_private_key"],
                host_public_key=kwargs["host_public_key"],
                port=self.port,
                timeout=kwargs["timeout"],
            )
        except Exception as exc:
            return NodeReportResult(outcome=report_error_outcome(exc))
        return NodeReportResult(
            outcome=REPORT_REPORTED, ssh_policy_status="applied", transport=report.transport.as_dict()
        )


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


@pytest.mark.asyncio
async def test_work_node_output_carries_the_same_evidence_as_connect(node_with_identity):
    node, identity = node_with_identity
    server, port = await _report_server(identity)
    adapter = _TransportAdapter(port)
    try:
        obs = await probe.observe_work_node(
            node.organization_id, node.id, timeout=10, factory=_factory(), adapter=adapter
        )
    finally:
        server.close()
    assert obs["trust"] == "verified"
    assert obs["authenticated"] is True
    assert obs["server_version"].startswith("SSH-2.0-AsyncSSH")
    assert obs["cipher"]
    assert obs["user"] == "bioaf-sync"
    assert "mac" in obs
    assert obs["host_key_sha256"].startswith("SHA256:")
    assert "PRIVATE KEY" not in str(obs)


@pytest.mark.asyncio
async def test_an_untrusted_work_node_is_reported_as_failed_trust(node_with_identity):
    node, _ = node_with_identity
    server, port = await _report_server(generate_node_identity())
    try:
        obs = await probe.observe_work_node(
            node.organization_id, node.id, timeout=10, factory=_factory(), adapter=_TransportAdapter(port)
        )
    finally:
        server.close()
    assert obs["trust"] == "failed"
    assert obs["authenticated"] is False
    assert obs["server_version"] is None and obs["cipher"] is None


@pytest.mark.asyncio
async def test_provider_and_configuration_loading_are_inside_the_deadline(node_with_identity, monkeypatch):
    import asyncio
    import time

    node, _ = node_with_identity

    async def slow_provider(factory):
        await asyncio.sleep(30)

    monkeypatch.setattr(probe, "_provider_adapter", slow_provider)
    started = time.monotonic()
    obs = await probe.observe_work_node(node.organization_id, node.id, timeout=1, factory=_factory())
    assert obs["error"] == "timeout"
    assert time.monotonic() - started < 3


def test_the_command_exits_on_time_even_when_an_sdk_thread_is_stuck():
    """A provider SDK call running in a worker thread cannot be cancelled; the command still ends on time."""
    import subprocess
    import sys
    import time
    from pathlib import Path

    script = (
        "import asyncio, json, sys, time\n"
        "import app.cli.ssh_transport_probe as p\n"
        "async def stuck(organization_id, session_id, timeout, **kw):\n"
        "    await asyncio.to_thread(time.sleep, 60)\n"
        "p.observe_work_node = stuck\n"
        "sys.exit(p.main(['work-node', '--organization-id', '1', '--session-id', '1', '--timeout', '1']))\n"
    )
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=30,
    )
    elapsed = time.monotonic() - started
    assert done.returncode == 1, done.stderr
    assert '"error": "timeout"' in done.stdout
    assert elapsed < 8, elapsed


def _run_cli_with(observe_source: str, timeout: str = "1"):
    import subprocess
    import sys
    import time
    from pathlib import Path

    script = (
        "import asyncio, sys, time\n"
        "import app.cli.ssh_transport_probe as p\n"
        f"{observe_source}\n"
        "p.observe_work_node = observe\n"
        f"sys.exit(p.main(['work-node', '--organization-id', '1', '--session-id', '1', '--timeout', '{timeout}']))\n"
    )
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=60,
        env={**__import__("os").environ, "BIOAF_COMPUTE_MODE": "kubernetes"},
    )
    return done, time.monotonic() - started


def test_the_command_exits_on_time_when_setup_blocks_the_event_loop():
    done, elapsed = _run_cli_with(
        "async def observe(organization_id, session_id, timeout, **kw):\n    time.sleep(30)\n"
    )
    assert done.returncode == 1, done.stderr
    assert '"error": "timeout"' in done.stdout
    assert elapsed < 6, elapsed


def test_the_command_exits_on_time_when_gce_credentials_block():
    """The real GCE report path, with a credential load that blocks (a slow metadata or key read)."""
    done, elapsed = _run_cli_with(
        "from unittest.mock import patch\n"
        "from app.adapters.work_nodes.gce import GCEWorkNodeProvider\n"
        "from app.settings_contract import ComputeMode\n"
        "async def observe(organization_id, session_id, timeout, **kw):\n"
        "    provider = GCEWorkNodeProvider(mode=ComputeMode.KUBERNETES)\n"
        "    provider._gcp_config = {'gcp_project_id': 'proj'}\n"
        "    with patch.object(provider, '_get_gcp_credentials', side_effect=lambda: time.sleep(30)):\n"
        "        await provider.report_vm('bioaf-worknode-1', 'us-central1-b', session_id=1,\n"
        "            sync_private_key='k', host_public_key='h', timeout=timeout)\n"
        "    return {'error': None}\n"
    )
    assert done.returncode == 1, done.stderr
    assert '"error": "timeout"' in done.stdout
    assert elapsed < 6, elapsed


def test_ctrl_c_ends_the_command_promptly_even_when_an_sdk_thread_is_stuck():
    """Interrupting the wait must not leave Python waiting on an uncancellable SDK worker thread at exit."""
    import os
    import signal
    import subprocess
    import sys
    import time
    from pathlib import Path

    script = (
        "import asyncio, sys, time\n"
        "import app.cli.ssh_transport_probe as p\n"
        "async def observe(organization_id, session_id, timeout, **kw):\n"
        "    print('started', file=sys.stderr, flush=True)\n"
        "    await asyncio.to_thread(time.sleep, 60)\n"
        "p.observe_work_node = observe\n"
        "sys.exit(p.main(['work-node', '--organization-id', '1', '--session-id', '1', '--timeout', '30']))\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "BIOAF_COMPUTE_MODE": "kubernetes"},
    )
    try:
        assert proc.stderr.readline().strip() == "started"
        time.sleep(0.2)  # let the SDK thread start sleeping
        interrupted = time.monotonic()
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            raise AssertionError("the probe did not exit within 5 seconds of Ctrl+C") from None
        elapsed = time.monotonic() - interrupted
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 130, proc.stderr.read()
    assert "interrupted" in proc.stderr.read()
    assert elapsed < 5, elapsed
