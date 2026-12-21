"""Tests for notebook output file discovery and registration."""

import pytest
import pytest_asyncio
from sqlalchemy import text


async def _ns(cs_id: int, name: str) -> str:
    """A URI inside the session's own storage namespace, the only place outputs may be registered from."""
    from app.adapters.models import StorageStore
    from app.adapters.registry import get_storage_adapter

    return await get_storage_adapter().resolve_uri(StorageStore.WORKING, f"sessions/{cs_id}/{name}")


@pytest_asyncio.fixture
async def session_with_experiment(session, admin_user):
    """Create a compute session linked to an experiment."""
    await session.execute(
        text("INSERT INTO experiments (id, organization_id, name, status) VALUES (:id, :org_id, :name, :status)"),
        {"id": 800, "org_id": admin_user.organization_id, "name": "Output Test Exp", "status": "registered"},
    )

    from app.models.notebook_session import ComputeSession
    from datetime import datetime, timezone

    cs = ComputeSession(
        user_id=admin_user.id,
        organization_id=admin_user.organization_id,
        session_type="jupyter",
        resource_profile="small",
        cpu_cores=2,
        memory_gb=4,
        experiment_id=800,
        status="running",
        started_at=datetime.now(timezone.utc),
    )
    session.add(cs)
    await session.flush()
    await session.commit()
    return cs


class TestOutputRegistration:
    @pytest.mark.asyncio
    async def test_register_outputs_creates_file_records(
        self, client, admin_token, session, admin_user, session_with_experiment
    ):
        """POST register-outputs should create File records with source_type=notebook_output."""
        cs = session_with_experiment
        response = await client.post(
            f"/api/v1/notebooks/sessions/{cs.id}/register-outputs",
            json={
                "outputs": [
                    {
                        "filename": "analysis.h5ad",
                        "size_bytes": 500_000_000,
                        "gcs_uri": await _ns(cs.id, "outputs/analysis.h5ad"),
                    },
                    {
                        "filename": "figure.png",
                        "size_bytes": 2_000_000,
                        "gcs_uri": await _ns(cs.id, "outputs/figure.png"),
                    },
                ],
            },
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["registered_count"] == 2

        # Verify File records
        result = await session.execute(
            text(
                "SELECT filename, source_type, source_notebook_session_id "
                "FROM files WHERE source_notebook_session_id = :sid ORDER BY filename"
            ),
            {"sid": cs.id},
        )
        rows = result.fetchall()
        assert len(rows) == 2
        assert rows[0][0] == "analysis.h5ad"
        assert rows[0][1] == "notebook_output"
        assert rows[0][2] == cs.id

    @pytest.mark.asyncio
    async def test_register_outputs_creates_session_file_rows(
        self, client, admin_token, session, admin_user, session_with_experiment
    ):
        """POST register-outputs should create NotebookSessionFile output rows."""
        cs = session_with_experiment
        await client.post(
            f"/api/v1/notebooks/sessions/{cs.id}/register-outputs",
            json={
                "outputs": [
                    {"filename": "result.csv", "size_bytes": 1_000, "gcs_uri": await _ns(cs.id, "result.csv")},
                ],
            },
            headers={"Authorization": f"Bearer {admin_token}"},
        )

        result = await session.execute(
            text("SELECT access_type FROM notebook_session_files WHERE session_id = :sid"),
            {"sid": cs.id},
        )
        rows = result.fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "output"

    @pytest.mark.asyncio
    async def test_register_outputs_excludes_system_files(
        self, client, admin_token, session, admin_user, session_with_experiment
    ):
        """System files like .bash_history should be excluded."""
        cs = session_with_experiment
        response = await client.post(
            f"/api/v1/notebooks/sessions/{cs.id}/register-outputs",
            json={
                "outputs": [
                    {"filename": ".bash_history", "size_bytes": 500, "gcs_uri": await _ns(cs.id, ".bash_history")},
                    {"filename": ".Rhistory", "size_bytes": 300, "gcs_uri": await _ns(cs.id, ".Rhistory")},
                    {"filename": "real_output.csv", "size_bytes": 1000, "gcs_uri": await _ns(cs.id, "real_output.csv")},
                ],
            },
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["registered_count"] == 1

    @pytest.mark.asyncio
    async def test_register_outputs_excludes_data_dir_files(
        self, client, admin_token, session, admin_user, session_with_experiment
    ):
        """Files from /data/ (inputs) should be excluded."""
        cs = session_with_experiment
        response = await client.post(
            f"/api/v1/notebooks/sessions/{cs.id}/register-outputs",
            json={
                "outputs": [
                    {
                        "filename": "data/input_file.h5ad",
                        "size_bytes": 500_000,
                        "gcs_uri": await _ns(cs.id, "data/input.h5ad"),
                    },
                    {
                        "filename": "notebook_output.ipynb",
                        "size_bytes": 10_000,
                        "gcs_uri": await _ns(cs.id, "output.ipynb"),
                    },
                ],
            },
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["registered_count"] == 1

    @pytest.mark.asyncio
    async def test_register_outputs_session_not_found(self, client, admin_token):
        """Registering outputs for a nonexistent session returns 404."""
        response = await client.post(
            "/api/v1/notebooks/sessions/99999/register-outputs",
            json={"outputs": [{"filename": "a.csv", "size_bytes": 100, "gcs_uri": "gs://x/a.csv"}]},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 404


# -- amendment step 4: one output eligibility rule ------------------------------------------------

_ELIGIBILITY = [
    # (filename, a backend listing keeps it, registered by Stop/recovery, registered by the manual route)
    ("results.csv", True, True, True),
    ("analysis/plot.png", True, True, True),
    ("data/input.h5ad", True, True, False),  # the route's own exclusion (inputs)
    (".bash_history", False, False, False),
    (".DS_Store", False, False, False),
    (".hidden", True, False, False),  # dotfiles without an extension: application rule
    (".gitignore", False, False, False),
    (".config.yaml", True, True, True),
    (".git/config", False, False, False),
    ("__pycache__", False, False, False),
    (".ipynb_checkpoints", False, False, False),
    (".cache", False, False, False),
    (".ssh", True, False, False),
]


@pytest.mark.parametrize("filename,listed,registered,manual", _ELIGIBILITY)
def test_output_eligibility_is_one_rule_with_the_routes_extra_exclusion(filename, listed, registered, manual):
    """The backend listing skips only system files (adapter); the application decides eligibility once, for
    Stop, recovery and the manual route (which keeps its extra exclusion of inputs under data/)."""
    from app.adapters.session_files import listing_skips
    from app.services.session_output_service import MANUAL_ROUTE_EXCLUDED_PREFIXES, output_eligible

    assert (not listing_skips(filename)) is listed
    assert output_eligible(filename) is registered
    assert output_eligible(filename, extra_prefixes=MANUAL_ROUTE_EXCLUDED_PREFIXES) is manual


def test_the_registration_route_keeps_no_copy_of_the_output_rules():
    from app.api import notebook_sessions

    for name in ("_file_type_from_extension", "_EXCLUDED_FILENAMES", "_EXCLUDED_PREFIXES"):
        assert not hasattr(notebook_sessions, name), name


@pytest.mark.asyncio
async def test_outputs_with_the_same_basename_in_different_folders_register_once_each(
    client, admin_token, session, session_with_experiment
):
    """Nested outputs that share a basename keep their own File identities, and a repeated registration
    (recovery after Stop, or the manual route again) creates none twice."""
    cs = session_with_experiment
    outputs = [
        {"filename": "results.csv", "size_bytes": 3, "gcs_uri": await _ns(cs.id, "outputs/a/results.csv")},
        {"filename": "results.csv", "size_bytes": 4, "gcs_uri": await _ns(cs.id, "outputs/b/results.csv")},
    ]
    for _ in range(2):
        response = await client.post(
            f"/api/v1/notebooks/sessions/{cs.id}/register-outputs",
            json={"outputs": outputs},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 200
    rows = (
        await session.execute(
            text("SELECT storage_uri FROM files WHERE source_notebook_session_id = :sid ORDER BY storage_uri"),
            {"sid": cs.id},
        )
    ).fetchall()
    assert [r[0] for r in rows] == sorted(str(o["gcs_uri"]) for o in outputs)
