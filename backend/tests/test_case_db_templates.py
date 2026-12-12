"""Prior-release baselines are built once per worker and cloned for every upgrade case.

``ReleaseTemplates`` keeps one immutable database per exact release commit and migration head. A case
gets its own writable clone; the template accepts no connections, so no case can change what later
cases start from. A build that fails leaves nothing behind, and closing drops every template.
"""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from tests.support import case_db as cdb
from tests.support.case_db import CaseDatabase, ReleaseTemplates


@pytest.fixture
def builds(monkeypatch):
    """A cheap stand-in for running a release's migrations: one table, one row naming the release."""
    calls: list[tuple[str, str]] = []

    def _build(commit: str, head: str, url: str):
        calls.append((commit, head))

        async def _run():
            conn = await asyncpg.connect(cdb.plain(url))
            try:
                await conn.execute("CREATE TABLE release_marker (commit text, head text)")
                await conn.execute("INSERT INTO release_marker VALUES ($1, $2)", commit, head)
            finally:
                await conn.close()

        asyncio.run(_run())

    monkeypatch.setattr(cdb.runner, "build", _build)
    return calls


@pytest.fixture
def templates():
    cdb.require_createdb()
    cache = ReleaseTemplates()
    yield cache
    cache.close()


def _case(templates: ReleaseTemplates, commit: str, head: str) -> CaseDatabase:
    case = CaseDatabase()
    templates.create_case(case, commit, head)
    return case


async def _fetch(case: CaseDatabase, sql: str):
    conn = await case.connect()
    try:
        return await conn.fetch(sql)
    finally:
        await conn.close()


async def _database_exists(name: str) -> bool:
    conn = await asyncpg.connect(cdb.plain(cdb.TEST_URL))
    try:
        return bool(await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name))
    finally:
        await conn.close()


def test_cases_of_one_release_share_one_build_and_never_each_others_rows(builds, templates):
    first, second = _case(templates, "c1", "101"), _case(templates, "c1", "101")
    try:
        asyncio.run(_fetch(first, "INSERT INTO release_marker VALUES ('written', 'by first')"))
        assert builds == [("c1", "101")]
        rows = asyncio.run(_fetch(second, "SELECT commit, head FROM release_marker"))
        assert [tuple(r) for r in rows] == [("c1", "101")]
    finally:
        asyncio.run(first.drop())
        asyncio.run(second.drop())


def test_another_commit_or_head_gets_its_own_build(builds, templates):
    cases = [_case(templates, "c1", "101"), _case(templates, "c2", "101"), _case(templates, "c1", "102")]
    try:
        assert builds == [("c1", "101"), ("c2", "101"), ("c1", "102")]
        rows = asyncio.run(_fetch(cases[1], "SELECT commit, head FROM release_marker"))
        assert [tuple(r) for r in rows] == [("c2", "101")]
    finally:
        for case in cases:
            asyncio.run(case.drop())


def test_the_template_itself_accepts_no_connection(builds, templates):
    case = _case(templates, "c1", "101")
    asyncio.run(case.drop())
    (name,) = templates.names()
    with pytest.raises(asyncpg.PostgresError):
        asyncio.run(asyncpg.connect(cdb.plain(cdb._with_database(cdb.TEST_URL, name))))


def test_a_failed_build_leaves_no_template_and_the_next_case_builds_again(builds, templates, monkeypatch):
    real = cdb.runner.build

    def _fail(commit, head, url):
        raise RuntimeError("migration failed")

    monkeypatch.setattr(cdb.runner, "build", _fail)
    with pytest.raises(RuntimeError):
        _case(templates, "c1", "101")
    assert templates.names() == []

    monkeypatch.setattr(cdb.runner, "build", real)
    case = _case(templates, "c1", "101")
    asyncio.run(case.drop())
    assert builds == [("c1", "101")]


def test_closing_drops_every_template(builds):
    cdb.require_createdb()
    cache = ReleaseTemplates()
    case = _case(cache, "c1", "101")
    asyncio.run(case.drop())
    names = cache.names()
    cache.close()
    assert names and not any(asyncio.run(_database_exists(n)) for n in names)
