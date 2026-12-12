"""Phase 22 (migration 028): notebook session K8s columns and platform_config keys.

The test schema is built by the real migration chain: the assertions read what the upgrade left,
in this test's own schema, and nothing inserts the seeds first."""

import pytest
from sqlalchemy import text


@pytest.mark.asyncio
async def test_notebook_sessions_has_k8s_columns(session):
    """New K8s columns exist on notebook_sessions table."""
    result = await session.execute(
        text("""
            SELECT column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = current_schema()
            AND table_name = 'compute_sessions'
            AND column_name IN (
                'k8s_pod_name', 'k8s_namespace', 'access_url',
                'gcs_home_prefix', 'last_activity_at'
            )
            ORDER BY column_name
        """)
    )
    columns = {row[0]: row[1] for row in result.fetchall()}

    assert "k8s_pod_name" in columns
    assert "k8s_namespace" in columns
    assert "access_url" in columns
    assert "gcs_home_prefix" in columns
    assert "last_activity_at" in columns

    assert columns["k8s_pod_name"] == "character varying"
    assert columns["k8s_namespace"] == "character varying"
    assert columns["access_url"] == "character varying"
    assert columns["gcs_home_prefix"] == "character varying"
    assert "timestamp" in columns["last_activity_at"]


@pytest.mark.asyncio
async def test_the_migrated_schema_has_the_notebook_keys_with_their_defaults(session):
    result = await session.execute(
        text("""
            SELECT key, value FROM platform_config
            WHERE key IN (
                'k8s_notebook_namespace',
                'notebook_idle_timeout_hours',
                'notebook_idle_warning_minutes',
                'bioaf_scrna_image',
                'artifact_registry_repo'
            )
        """)
    )
    assert sorted(result.fetchall()) == [
        ("artifact_registry_repo", "null"),
        ("bioaf_scrna_image", "null"),
        ("k8s_notebook_namespace", "bioaf-notebooks"),
        ("notebook_idle_timeout_hours", "4"),
        ("notebook_idle_warning_minutes", "15"),
    ]
