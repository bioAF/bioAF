"""Pagination on the list routes that declare no application bound.

Recorded decision (owner decision pending): these keep their currently accepted
range. Defaults stay per route, page_size 0 answers an empty page, and an
oversized page_size is honored, not clamped or rejected. Routes that already
declare bounds, and the assistant's 1-100 clamp, keep them. /api/experiments is bounded
1-100 by owner decision (2026-11-14, issues #104/#105; tests/test_experiment_list_paging.py).
"""

import pytest
import pytest_asyncio

from app.models.experiment import Experiment

# path, default page_size, whether the envelope echoes page and page_size
UNBOUNDED = [
    ("/api/datasets", 25),
    ("/api/documents", 25),
    ("/api/experiments/{e}/files", 25),
    ("/api/experiments/{e}/audit", 25),
    ("/api/files", 25),
    ("/api/plots", 25),
    ("/api/samples", 100),
    ("/api/search?q=x", 25),
]
OPENAPI_UNBOUNDED = {
    ("/api/datasets", 25),
    ("/api/documents", 25),
    ("/api/experiments/{experiment_id}/files", 25),
    ("/api/experiments/{experiment_id}/audit", 25),
    ("/api/files", 25),
    ("/api/gitops/commits", 20),
    ("/api/plots", 25),
    ("/api/samples", 100),
    ("/api/search", 25),
}


@pytest.fixture
def headers(admin_token) -> dict:
    return {"Authorization": f"Bearer {admin_token}"}


@pytest_asyncio.fixture
async def experiment_id(session, admin_user) -> int:
    exp = Experiment(organization_id=admin_user.organization_id, name="Paging")
    session.add(exp)
    await session.commit()
    return exp.id


def _url(path: str, experiment_id: int, query: str = "") -> str:
    path = path.format(e=experiment_id)
    if not query:
        return path
    return f"{path}{'&' if '?' in path else '?'}{query}"


@pytest.mark.parametrize("path,default_size", UNBOUNDED)
@pytest.mark.asyncio
async def test_defaults_are_echoed(client, headers, experiment_id, path, default_size):
    response = await client.get(_url(path, experiment_id), headers=headers)
    assert response.status_code == 200
    assert (response.json()["page"], response.json()["page_size"]) == (1, default_size)


@pytest.mark.parametrize("path,default_size", UNBOUNDED)
@pytest.mark.parametrize("size", [0, 100000])
@pytest.mark.asyncio
async def test_every_route_accepts_an_empty_and_an_oversized_page(
    client, headers, experiment_id, path, default_size, size
):
    response = await client.get(_url(path, experiment_id, f"page_size={size}&page=2"), headers=headers)
    assert response.status_code == 200
    assert (response.json()["page"], response.json()["page_size"]) == (2, size)


# --- populated paging: limits, boundaries, no duplicates or omissions ------------------------------

ROWS = 105  # above any 100-row clamp, so an oversized page proves it is honored


async def _seed_samples(session, experiment_id: int) -> list[int]:
    from app.models.sample import Sample

    samples = [Sample(experiment_id=experiment_id, external_id=f"S{i:03d}") for i in range(ROWS)]
    session.add_all(samples)
    await session.commit()
    return [s.id for s in samples]  # the route orders by experiment name, then external id


async def _seed_files(session, admin_user, experiment_id: int) -> list[int]:
    from datetime import UTC, datetime, timedelta

    from app.models.file import File

    start = datetime(2026, 1, 1, tzinfo=UTC)
    files = [
        File(
            organization_id=admin_user.organization_id,
            experiment_id=experiment_id,
            gcs_uri=f"gs://raw/f{i:03d}.fastq.gz",
            filename=f"f{i:03d}.fastq.gz",
            file_type="fastq",
            created_at=start + timedelta(minutes=i),
        )
        for i in range(ROWS)
    ]
    session.add_all(files)
    await session.commit()
    return [f.id for f in reversed(files)]  # newest first


async def _ids(client, headers, path: str, key: str, query: str) -> tuple[list[int], int]:
    response = await client.get(f"{path}?{query}", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    return [row["id"] for row in body[key]], body["total"]


PAGED = [("/api/samples", "samples"), ("/api/files", "files")]


async def _seed(path, session, admin_user, experiment_id) -> list[int]:
    if path == "/api/samples":
        return await _seed_samples(session, experiment_id)
    return await _seed_files(session, admin_user, experiment_id)


@pytest.mark.parametrize("path,key", PAGED)
@pytest.mark.parametrize("size", [1, 10, 40])
@pytest.mark.asyncio
async def test_paging_through_returns_every_row_once_in_order(
    client, session, admin_user, headers, experiment_id, path, key, size
):
    expected = await _seed(path, session, admin_user, experiment_id)
    seen: list[int] = []
    page = 1
    while True:
        ids, total = await _ids(client, headers, path, key, f"page={page}&page_size={size}")
        assert total == ROWS
        if not ids:
            break
        assert len(ids) == min(size, ROWS - len(seen))
        seen += ids
        page += 1
    assert page - 1 == -(-ROWS // size)
    assert seen == expected


@pytest.mark.parametrize("path,key", PAGED)
@pytest.mark.asyncio
async def test_page_size_boundaries_on_populated_data(client, session, admin_user, headers, experiment_id, path, key):
    expected = await _seed(path, session, admin_user, experiment_id)
    assert await _ids(client, headers, path, key, "page_size=0") == ([], ROWS)
    assert await _ids(client, headers, path, key, "page_size=101") == (expected[:101], ROWS)
    assert await _ids(client, headers, path, key, "page_size=100000") == (expected, ROWS)
    assert await _ids(client, headers, path, key, "page=3&page_size=100") == ([], ROWS)


@pytest.mark.parametrize("size,returned", [(0, 1), (1, 1), (100, 100), (101, 100), (100000, 100)])
@pytest.mark.asyncio
async def test_assistant_conversations_still_clamp_to_1_through_100(
    client, session, admin_user, headers, size, returned
):
    from app.models.assistant import AssistantConversation

    session.add_all(
        AssistantConversation(organization_id=admin_user.organization_id, user_id=admin_user.id) for _ in range(105)
    )
    await session.commit()
    response = await client.get(f"/api/assistant/conversations?page_size={size}", headers=headers)
    assert response.status_code == 200
    assert response.json()["total"] == 105
    assert len(response.json()["conversations"]) == returned


def _query_param(spec: dict, name: str) -> dict:
    return next(p for p in spec.get("parameters", []) if p["name"] == name)["schema"]


def test_openapi_declares_no_bound_on_the_unbounded_routes():
    from app.main import app

    paths = app.openapi()["paths"]
    for path, default_size in OPENAPI_UNBOUNDED:
        spec = paths[path]["get"]
        page, size = _query_param(spec, "page"), _query_param(spec, "page_size")
        assert (page.get("default"), size.get("default")) == (1, default_size), path
        for schema in (page, size):
            assert not {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"} & set(schema), path


def test_bounded_routes_keep_their_bounds():
    from app.main import app

    paths = app.openapi()["paths"]
    assert _query_param(paths["/api/pipeline-runs"]["get"], "page_size") == {
        "type": "integer",
        "maximum": 200,
        "minimum": 1,
        "default": 25,
        "title": "Page Size",
    }
    assert _query_param(paths["/api/audit"]["get"], "page_size")["maximum"] == 100
