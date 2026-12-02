"""Request parameter extraction keeps its contract and stays linear in the number of parameters.

FastAPI below 0.163.2 rescanned the whole query/header/form multidict for every unused key
(GHSA-f56c-v883-vx8r), which is quadratic in distinct keys. The real routes below pin the request
contract the patched release must keep; the isolated app pins the advisory's shape.
"""

import asyncio
import io
import time

import pytest
import pytest_asyncio
from fastapi import FastAPI, Query
from pydantic import BaseModel
from sqlalchemy import func, select

from app.models.experiment import Experiment
from app.models.sample import Sample


@pytest.fixture
def headers(admin_token) -> dict:
    return {"Authorization": f"Bearer {admin_token}"}


@pytest_asyncio.fixture
async def experiment_id(session, admin_user) -> int:
    exp = Experiment(organization_id=admin_user.organization_id, name="Extraction")
    session.add(exp)
    await session.commit()
    return exp.id


def _multipart(fields: list[tuple[str, str]], csv: bytes) -> tuple[bytes, dict]:
    boundary = "bioafboundary"
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="s.csv"\r\n'
        f"Content-Type: text/csv\r\n\r\n".encode()
        + csv
        + f"\r\n--{boundary}--\r\n".encode()
    )
    return b"".join(parts), {"content-type": f"multipart/form-data; boundary={boundary}"}


async def _sample_count(session, experiment_id: int) -> int:
    session.expire_all()
    return (await session.execute(select(func.count()).where(Sample.experiment_id == experiment_id))).scalar_one()


# --- repeated query values on a real route -----------------------------------


@pytest.mark.asyncio
async def test_repeated_list_query_values_are_all_extracted(client, headers):
    ok = await client.get("/api/lab-knowledge/sdrs?category_id=1&category_id=2&status=draft", headers=headers)
    assert ok.status_code == 200

    # The third repeated value is validated in its own position, so every occurrence was extracted.
    bad = await client.get("/api/lab-knowledge/sdrs?category_id=1&category_id=2&category_id=x", headers=headers)
    assert bad.status_code == 422
    locs = [tuple(e["loc"]) for e in bad.json()["detail"]]
    assert ("query", "category_id", 2) in locs


@pytest.mark.asyncio
async def test_unknown_query_parameters_are_ignored(client, headers):
    noisy = "&".join(f"k{i}=v" for i in range(500))
    response = await client.get(f"/api/lab-knowledge/sdrs?{noisy}", headers=headers)
    assert response.status_code == 200


# --- form extras on a real upload route --------------------------------------


@pytest.mark.asyncio
async def test_extra_form_fields_do_not_change_the_csv_confirm_upload(client, headers, session, experiment_id):
    csv = b"external_id,organism\nA,Human\nB,Mouse\n"
    url = f"/api/experiments/{experiment_id}/samples/upload/confirm"

    extras = [(f"extra{i}", "v") for i in range(900)] + [("repeat", "v")] * 50
    body, content_type = _multipart([("column_mappings", "{}"), *extras], csv)
    response = await client.post(url, content=body, headers={**headers, **content_type})

    assert response.status_code == 200, response.text
    assert await _sample_count(session, experiment_id) == 2


@pytest.mark.asyncio
async def test_form_fields_over_the_parser_cap_are_rejected_without_writing(client, headers, session, experiment_id):
    csv = b"external_id,organism\nA,Human\n"
    url = f"/api/experiments/{experiment_id}/samples/upload/confirm"

    extras = [(f"extra{i}", "v") for i in range(1001)]
    body, content_type = _multipart([("column_mappings", "{}"), *extras], csv)
    response = await client.post(url, content=body, headers={**headers, **content_type})

    assert response.status_code == 400
    assert await _sample_count(session, experiment_id) == 0


# --- the advisory's shape, isolated ------------------------------------------


class _Filters(BaseModel):
    limit: int = 10


def _model_query_app() -> FastAPI:
    app = FastAPI()

    @app.get("/filtered")
    def filtered(filters: _Filters = Query()):
        return {"limit": filters.limit}

    return app


async def _asgi_get(app: FastAPI, query: bytes) -> tuple[int, float]:
    # Called directly: httpx refuses URLs over 64 KB, and no real server is involved.
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/filtered",
        "raw_path": b"/filtered",
        "root_path": "",
        "query_string": query,
        "headers": [(b"host", b"test")],
        "client": ("test", 1),
        "server": ("test", 80),
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    started = time.perf_counter()
    await app(scope, receive, send)
    return sent[0]["status"], time.perf_counter() - started


def test_model_query_extraction_is_linear_in_distinct_keys():
    """16000 distinct keys: about 2.4 s on FastAPI 0.162.2, about 0.01 s on 0.165.0."""
    app = _model_query_app()
    asyncio.run(_asgi_get(app, b"limit=3"))  # warm route compilation

    status, elapsed = asyncio.run(_asgi_get(app, "&".join(f"k{i}=v" for i in range(16000)).encode()))

    assert status == 200
    assert elapsed < 1.0, f"16000-key model query took {elapsed:.2f}s"
