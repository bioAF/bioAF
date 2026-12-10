"""The cluster transport probe's installation mode: the Installation's own cluster client and an organization's session.

``--installation`` uses the notebook adapter's API client (endpoint, CA and token from platform configuration),
exactly as the backend does, instead of files. ``exec`` needs ``--organization-id`` and ``--session-id``: the session
is looked up within that organization, must be a running notebook, and its pod comes from the adapter's own
``resolve_workload``. The adapter is stood in for at those two calls; the clients and connections are the product's.
"""

import pytest
import pytest_asyncio

from app.adapters.kubernetes.connection import api_client_for
from app.adapters.models import NotebookWorkload
from app.cli import cluster_transport_probe as probe
from app.models.notebook_session import ComputeSession
from tests.support import tls_certs
from tests.test_cluster_transport_probe import NS, POD, TOKEN, _api_server


def _factory():
    from app.database import async_session_factory

    return async_session_factory


class _Adapter:
    def __init__(self, port, ca):
        self._port, self._ca = port, ca
        self.resolved = []

    async def _get_api_client_async(self):
        return api_client_for(f"https://localhost:{self._port}", self._ca, "authorization", f"Bearer {TOKEN}")

    def resolve_workload(self, ns):
        self.resolved.append(ns.id)
        return (
            NotebookWorkload(
                session_id=ns.id,
                user_id=ns.user_id,
                session_type=ns.session_type,
                namespace=NS,
                pod_name=POD,
                service_name=POD,
                organization_id=ns.organization_id,
            ),
            None,
        )


@pytest_asyncio.fixture
async def notebook(session, comp_bio_user):
    nb = ComputeSession(
        user_id=comp_bio_user.id,
        organization_id=comp_bio_user.organization_id,
        session_type="jupyter",
        resource_profile="small",
        cpu_cores=2,
        memory_gb=4,
        status="running",
        k8s_pod_name=POD,
        k8s_namespace=NS,
    )
    session.add(nb)
    await session.commit()
    return nb


@pytest.fixture
def certs(tmp_path):
    return tls_certs.issue(tmp_path, ["localhost"])


@pytest.mark.asyncio
async def test_rest_uses_the_installation_cluster_client(certs):
    async with _api_server(certs) as port:
        adapter = _Adapter(port, certs.ca.read_bytes())
        results = await probe.run_installation(["rest"], timeout=10, factory=_factory(), adapter=adapter)
    assert [r["outcome"] for r in results] == ["ok"]
    assert results[0]["target"] == f"localhost:{port}"


@pytest.mark.asyncio
async def test_exec_reaches_the_organizations_running_session_pod(certs, notebook):
    async with _api_server(certs) as port:
        adapter = _Adapter(port, certs.ca.read_bytes())
        results = await probe.run_installation(
            ["exec"],
            organization_id=notebook.organization_id,
            session_id=notebook.id,
            timeout=10,
            factory=_factory(),
            adapter=adapter,
        )
    assert [r["outcome"] for r in results] == ["ok"]
    assert adapter.resolved == [notebook.id]


@pytest.mark.asyncio
async def test_another_organizations_session_is_not_found_and_nothing_connects(certs, notebook):
    adapter = _Adapter(9, certs.ca.read_bytes())
    results = await probe.run_installation(
        ["exec"],
        organization_id=notebook.organization_id + 1000,
        session_id=notebook.id,
        timeout=5,
        factory=_factory(),
        adapter=adapter,
    )
    assert [r["outcome"] for r in results] == ["session_not_found"]
    assert adapter.resolved == []


@pytest.mark.asyncio
async def test_a_stopped_session_is_not_running(certs, notebook, session):
    notebook.status = "stopped"
    await session.commit()
    adapter = _Adapter(9, certs.ca.read_bytes())
    results = await probe.run_installation(
        ["exec"],
        organization_id=notebook.organization_id,
        session_id=notebook.id,
        timeout=5,
        factory=_factory(),
        adapter=adapter,
    )
    assert [r["outcome"] for r in results] == ["session_not_running"]


def test_installation_mode_rejects_files_and_gateway_transports(capsys):
    assert probe.main(["rest", "--installation", "--ca-file", "/dev/null"]) == 2
    assert probe.main(["gateway-http", "--installation", "--organization-id", "1", "--session-id", "2"]) == 2
    assert probe.main(["exec", "--installation"]) == 2
    assert probe.main(["rest", "--installation", "--api-server", "https://x.test:1"]) == 2
