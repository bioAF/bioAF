"""Requested provenance reports in exports: bounded before work, rendered off the loop, owned (plan 24)."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import io
import threading
import time
import zipfile
from collections.abc import Callable

import pytest
from sqlalchemy import text

from app.services.data_export import resources
from app.services.provenance.report_service import ProvenanceReportService
from app.services.provenance.schema import ReportOutput


@pytest.fixture
def store(tmp_path, monkeypatch):
    from app.adapters.storage import gcs
    from app.config import settings

    monkeypatch.setattr(gcs, "LOCAL_DATA_ROOT", str(tmp_path / "objects"))
    monkeypatch.setattr(settings, "export_scratch_dir", str(tmp_path / "scratch"))
    monkeypatch.setattr(
        resources,
        "disk_probe",
        lambda path: lambda: resources.DiskSpace(free=500 * resources.GiB, total=1000 * resources.GiB),
    )
    return tmp_path / "scratch"


@pytest.fixture(autouse=True)
def _slot_is_free_after_each_test():
    yield
    assert not resources.SLOT.busy


@pytest.fixture
def headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}


async def _seed(session, org: int, *, samples: int = 0, files: int = 0) -> None:
    await session.execute(
        text("INSERT INTO projects (id, organization_id, name, status) VALUES (1, :o, 'P', 'active')"), {"o": org}
    )
    await session.execute(
        text("INSERT INTO experiments (id, organization_id, project_id, name, status) VALUES (1, :o, 1, 'E', 'x')"),
        {"o": org},
    )
    await session.execute(
        text(
            "INSERT INTO samples (experiment_id, external_id, status, organism) "
            "SELECT 1, 'S'||g, 'registered', 'Homo sapiens' FROM generate_series(1, :n) g"
        ),
        {"n": samples},
    )
    await session.execute(
        text(
            "INSERT INTO files (organization_id, filename, gcs_uri, storage_uri, file_type, size_bytes, experiment_id,"
            " source_type, storage_deleted) SELECT :o, 'f'||g||'.csv', 'gs://b/f'||g, 'gs://b/f'||g, 'csv', 1, 1,"
            " 'upload', true FROM generate_series(1, :n) g"
        ),
        {"o": org, "n": files},
    )
    await session.commit()


def _post(client, headers, path="/api/experiments/1/export/data"):
    return client.post(
        path,
        json={"delivery_method": "direct", "include_fastq": False, "include_provenance": True},
        headers=headers,
    )


def _spy(monkeypatch, name: str) -> list:
    calls = []
    real = getattr(ProvenanceReportService, name)

    def spy(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(ProvenanceReportService, name, spy)
    return calls


async def _until(predicate, seconds: float = 5) -> None:
    for _ in range(int(seconds / 0.02)):
        if predicate():
            return
        await asyncio.sleep(0.02)
    assert predicate()


@pytest.mark.parametrize("path", ["/api/experiments/1/export/data", "/api/projects/1/export/data"])
@pytest.mark.asyncio
async def test_too_many_records_are_refused_before_they_are_read(
    client, session, admin_user, headers, store, monkeypatch, path
):
    from sqlalchemy import event

    monkeypatch.setattr(resources, "PROVENANCE_MAX_ROWS", 3)
    rendered = _spy(monkeypatch, "render")
    await _seed(session, admin_user.organization_id, samples=4)
    materialized = []

    def record(conn, cursor, statement, params, context, executemany):
        # The sample manifest streams samples ordered by id (bounded on its own); the report reads do not.
        if statement.lstrip().upper().startswith("SELECT SAMPLES.") and "ORDER BY samples.id" not in statement:
            materialized.append(statement)

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        resp = await _post(client, headers, path)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert resp.status_code == 413
    assert "provenance report" in resp.json()["detail"]
    assert "without the provenance report" in resp.json()["detail"]
    assert rendered == []
    assert materialized == []


@pytest.mark.asyncio
async def test_a_report_too_large_to_render_is_refused_before_rendering(
    client, session, admin_user, headers, store, monkeypatch
):
    monkeypatch.setattr(resources, "PROVENANCE_MAX_REPORT_BYTES", 2_000)
    rendered = _spy(monkeypatch, "render")
    await _seed(session, admin_user.organization_id, samples=50)

    resp = await _post(client, headers)

    assert resp.status_code == 413
    assert "KiB" in resp.json()["detail"]
    assert rendered == []


@pytest.mark.asyncio
async def test_the_measured_envelope_admits_a_typical_experiment_and_refuses_a_large_one(
    client, session, admin_user, headers, store
):
    """Defaults: ~300 samples renders; 1,000 samples and 1,000 files (~700 KiB of report) does not."""
    await _seed(session, admin_user.organization_id, samples=300)

    ok = await _post(client, headers)

    assert ok.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(ok.content))
    assert any("/provenance/" in n for n in zf.namelist())

    await session.execute(
        text(
            "INSERT INTO samples (experiment_id, external_id, status, organism) "
            "SELECT 1, 'T'||g, 'registered', 'Homo sapiens' FROM generate_series(1, 700) g"
        )
    )
    await session.execute(
        text(
            "INSERT INTO files (organization_id, filename, gcs_uri, storage_uri, file_type, size_bytes, experiment_id,"
            " source_type, deleted_at) SELECT :o, 'f'||g||'.csv', 'gs://b/f'||g, 'gs://b/f'||g, 'csv', 1, 1,"
            " 'upload', now() FROM generate_series(1, 1000) g"
        ),
        {"o": admin_user.organization_id},
    )
    await session.commit()

    refused = await _post(client, headers)

    assert refused.status_code == 413


@pytest.mark.asyncio
async def test_rendering_runs_off_the_event_loop(client, session, admin_user, headers, store, monkeypatch):
    def slow_render(entity_type, entity_id, json_report, format="json"):
        time.sleep(0.4)  # the PDF renderer is pure CPU
        return ReportOutput(content=b"pdf", content_type="application/zip", filename="r.zip")

    monkeypatch.setattr(ProvenanceReportService, "render", staticmethod(slow_render))
    await _seed(session, admin_user.organization_id, samples=2)
    delays = []

    async def heartbeat():
        while True:
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            delays.append(time.perf_counter() - t - 0.01)

    assert (await _post(client, headers)).status_code == 200  # warm: first-request imports and caches
    beat = asyncio.create_task(heartbeat())
    resp = await _post(client, headers)
    await asyncio.sleep(0.05)
    beat.cancel()

    assert resp.status_code == 200
    assert max(delays) < 0.1


def _blocking_render(monkeypatch):
    started, release = threading.Event(), threading.Event()

    def render(entity_type, entity_id, json_report, format="json"):
        started.set()
        release.wait(10)
        return ReportOutput(content=b"pdf", content_type="application/zip", filename="r.zip")

    monkeypatch.setattr(ProvenanceReportService, "render", staticmethod(render))
    return started, release


def _prepare(session, org):
    from app.services import export_service

    return export_service.prepare_experiment_export(
        session, 1, org, include_fastq=False, include_provenance=True, user_email="a@b"
    )


@pytest.mark.asyncio
async def test_a_cancelled_export_keeps_the_slot_until_rendering_stops(session, admin_user, store, monkeypatch):
    monkeypatch.setattr(resources, "SETTLE_SECONDS", 0.1)  # the request stops waiting; the render does not
    started, release = _blocking_render(monkeypatch)
    await _seed(session, admin_user.organization_id, samples=2)

    task = asyncio.create_task(_prepare(session, admin_user.organization_id))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert resources.SLOT.busy and any(store.iterdir())  # the render thread still owns them
    release.set()
    await _until(lambda: not resources.SLOT.busy)
    assert not any(store.iterdir())


@pytest.mark.asyncio
async def test_a_render_past_the_deadline_fails_and_keeps_the_slot_until_it_stops(
    session, admin_user, store, monkeypatch
):
    from app.exceptions import ExportTimeoutError

    # The deadline must pass while the render runs (it blocks for up to 10 s), not during the work
    # before it: 0.5 s was sometimes spent before rendering began on a loaded CI runner.
    monkeypatch.setattr(resources, "BUILD_DEADLINE", 3)
    monkeypatch.setattr(resources, "SETTLE_SECONDS", 0.05)
    started, release = _blocking_render(monkeypatch)
    await _seed(session, admin_user.organization_id, samples=2)

    with pytest.raises(ExportTimeoutError):
        await _prepare(session, admin_user.organization_id)

    assert started.is_set()
    assert resources.SLOT.busy
    release.set()
    await _until(lambda: not resources.SLOT.busy)
    assert not any(store.iterdir())


@pytest.mark.asyncio
async def test_a_render_failure_fails_the_export(client, session, admin_user, headers, store, monkeypatch):
    def broken(entity_type, entity_id, json_report, format="json"):
        raise MemoryError("pdf")

    monkeypatch.setattr(ProvenanceReportService, "render", staticmethod(broken))
    await _seed(session, admin_user.organization_id, samples=2)

    resp = await _post(client, headers)

    assert resp.status_code == 409
    assert resp.json()["code"] == "export_content_unavailable"


# -- Every gathered collection is bounded before it is read (fifth review) ------------------------


def _rss_mib() -> int:
    import os
    import subprocess

    return (
        int(subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())], capture_output=True, text=True).stdout) // 1024
    )


# A refused report loaded or rendered on the loop holds it for seconds. Shared CI runners with parallel
# workers delay the heartbeat by up to ~1 s on their own, so a tighter bound fails without a regression.
HEAVY_EXPORT_MAX_LOOP_DELAY = 2.0


@contextlib.asynccontextmanager
async def _loop_heartbeat():
    """Measure how long the event loop is held: a 10 ms heartbeat's lateness, less the time the loop spent in
    Python's garbage collector meanwhile. A collection belongs to the test worker (whose heap grows over a full
    run; pauses of seconds were measured), not to the code under test. Yields the list of delays (seconds)."""
    in_gc = {"total": 0.0, "since": 0.0}

    def on_gc(phase, _info):
        if phase == "start":
            in_gc["since"] = time.perf_counter()
        else:
            in_gc["total"] += time.perf_counter() - in_gc["since"]

    delays: list[float] = []

    async def heartbeat():
        while True:
            t, collected = time.perf_counter(), in_gc["total"]
            await asyncio.sleep(0.01)
            delays.append(time.perf_counter() - t - 0.01 - (in_gc["total"] - collected))

    gc.callbacks.append(on_gc)
    beat = asyncio.create_task(heartbeat())
    try:
        yield delays
        await asyncio.sleep(0.05)
    finally:
        beat.cancel()
        gc.callbacks.remove(on_gc)


async def _heavy_export(client, headers, path="/api/experiments/1/export/data"):
    """Export with provenance while sampling RSS and the loop heartbeat; returns (resp, growth MiB, max delay s)."""
    idle = _rss_mib()
    peak = {"v": idle}
    stop = threading.Event()

    def sampler():
        while not stop.is_set():
            peak["v"] = max(peak["v"], _rss_mib())
            time.sleep(0.02)

    threading.Thread(target=sampler, daemon=True).start()
    async with _loop_heartbeat() as delays:
        resp = await _post(client, headers, path)
    stop.set()
    return resp, peak["v"] - idle, max(delays)


@pytest.mark.asyncio
async def test_the_heartbeat_catches_code_that_holds_the_loop():
    async with _loop_heartbeat() as delays:
        await asyncio.sleep(0.03)
        time.sleep(0.15)  # blocking work on the loop
        await asyncio.sleep(0.03)
    assert max(delays) >= 0.1


@pytest.mark.asyncio
async def test_the_heartbeat_does_not_count_the_test_workers_garbage_collection():
    """A 150 ms collection on the loop, signalled the way the collector signals one (gc.callbacks start/stop):
    a real one that long needs a heap of millions of objects, which a long-lived worker has and a unit test should
    not build."""
    async with _loop_heartbeat() as delays:
        await asyncio.sleep(0.03)
        for callback in list(gc.callbacks):
            callback("start", {"generation": 2})
        time.sleep(0.15)
        for callback in list(gc.callbacks):
            callback("stop", {"generation": 2, "collected": 0, "uncollectable": 0})
        await asyncio.sleep(0.03)
    assert max(delays) < 0.1


@pytest.mark.asyncio
async def test_a_huge_audit_history_is_refused_without_loading_it(client, session, admin_user, headers, store):
    await _seed(session, admin_user.organization_id)
    assert (await _post(client, headers)).status_code == 200  # warm
    await session.execute(
        text(
            "INSERT INTO audit_log (entity_type, entity_id, action, details_json) "
            "SELECT 'experiment', 1, 'updated', jsonb_build_object('note', repeat('x', 200)) "
            "FROM generate_series(1, 100000)"
        )
    )
    await session.commit()

    resp, growth, delay = await _heavy_export(client, headers)

    assert resp.status_code == 413
    assert "provenance report" in resp.json()["detail"]
    assert growth < 64
    assert delay < HEAVY_EXPORT_MAX_LOOP_DELAY


@pytest.mark.asyncio
async def test_one_huge_payload_is_refused_by_width_not_count(client, session, admin_user, headers, store):
    await _seed(session, admin_user.organization_id)
    await session.execute(
        text(
            "INSERT INTO audit_log (entity_type, entity_id, action, details_json) "
            "VALUES ('experiment', 1, 'updated', jsonb_build_object('blob', repeat('y', 20000000)))"
        )
    )
    await session.commit()

    resp, growth, _ = await _heavy_export(client, headers)

    assert resp.status_code == 413
    assert growth < 64


@pytest.mark.asyncio
async def test_many_pipeline_processes_are_refused_before_loading(
    client, session, admin_user, headers, store, monkeypatch
):

    from sqlalchemy import event

    rendered = _spy(monkeypatch, "render")
    materialized = []

    def record(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("SELECT PIPELINE_PROCESSES."):
            materialized.append(statement)

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    await _seed(session, admin_user.organization_id)
    run = await session.execute(
        text(
            "INSERT INTO pipeline_runs (organization_id, experiment_id, pipeline_name, status) "
            "VALUES (:o, 1, 'p', 'completed') RETURNING id"
        ),
        {"o": admin_user.organization_id},
    )
    run_id = run.scalar_one()
    await session.execute(
        text(
            "INSERT INTO pipeline_processes (pipeline_run_id, process_name, status) "
            "SELECT :r, 'proc'||g, 'completed' FROM generate_series(1, 20000) g"
        ),
        {"r": run_id},
    )
    await session.commit()

    try:
        resp = await _post(client, headers)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert resp.status_code == 413
    assert rendered == []
    assert materialized == []


@pytest.mark.asyncio
async def test_a_project_report_is_bounded_too(client, session, admin_user, headers, store):
    await _seed(session, admin_user.organization_id)
    await session.execute(
        text(
            "INSERT INTO audit_log (entity_type, entity_id, action, details_json) "
            "SELECT 'project', 1, 'updated', jsonb_build_object('note', repeat('x', 200)) "
            "FROM generate_series(1, 100000)"
        )
    )
    await session.commit()

    resp, growth, delay = await _heavy_export(client, headers, "/api/projects/1/export/data")

    assert resp.status_code == 413
    assert growth < 64
    assert delay < HEAVY_EXPORT_MAX_LOOP_DELAY


@pytest.mark.asyncio
async def test_the_standalone_report_api_is_unchanged_without_a_budget(session, admin_user):
    """Only exports pass a budget; other callers gather exactly as before."""
    await _seed(session, admin_user.organization_id, samples=3)

    report = await ProvenanceReportService.gather_report(session, "experiment", 1, admin_user.organization_id, "a@b")

    assert len(report["entity"]["samples"]) == 3


# -- Every report is admitted before any is rendered (bug fix 10) ---------------------------------


def _audit_reads(session, entity_type: str) -> tuple[list[str], Callable[[], None]]:
    """Statements that fetch ``entity_type``'s audit rows into Python; the count/width measurement is allowed."""
    from sqlalchemy import event

    fetched: list[str] = []

    def record(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("SELECT * FROM AUDIT_LOG") and f"entity_type = '{entity_type}'" in (
            statement
        ):
            fetched.append(statement)

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    return fetched, lambda: event.remove(engine, "before_cursor_execute", record)


async def _audit(session, entity_type: str, entity_id: int, *, rows: int = 1, width: int = 20) -> None:
    await session.execute(
        text(
            "INSERT INTO audit_log (entity_type, entity_id, action, details_json) "
            "SELECT :t, :i, 'updated', jsonb_build_object('note', repeat('x', :w)) FROM generate_series(1, :n)"
        ),
        {"t": entity_type, "i": entity_id, "w": width, "n": rows},
    )
    await session.commit()


async def _second_experiment(session, org: int) -> None:
    """Experiment 2 in project 1, ordered after experiment 1: exports plan experiments in UUID order."""
    await session.execute(
        text("UPDATE experiments SET uuid = '00000000-0000-0000-0000-000000000001' WHERE id = 1"),
    )
    await session.execute(
        text(
            "INSERT INTO experiments (id, uuid, organization_id, project_id, name, status) "
            "VALUES (2, '00000000-0000-0000-0000-000000000002', :o, 1, 'E2', 'x')"
        ),
        {"o": org},
    )
    await session.commit()


@pytest.mark.parametrize("too_wide", [False, True], ids=["rows", "width"])
@pytest.mark.parametrize(
    ("path", "entity_type"),
    [("/api/experiments/1/export/data", "experiment"), ("/api/projects/1/export/data", "project")],
    ids=["experiment", "project"],
)
@pytest.mark.asyncio
async def test_an_oversized_audit_history_is_refused_before_it_is_fetched_or_anything_renders(
    client, session, admin_user, headers, store, monkeypatch, path, entity_type, too_wide
):
    """A cold request: no earlier export has run in this process."""
    monkeypatch.setattr(resources, "PROVENANCE_MAX_ROWS", 40)
    monkeypatch.setattr(resources, "PROVENANCE_MAX_ROW_BYTES", 20_000)
    rendered = _spy(monkeypatch, "render")
    await _seed(session, admin_user.organization_id)
    if too_wide:
        await _audit(session, entity_type, 1, width=30_000)
    else:
        await _audit(session, entity_type, 1, rows=50)
    fetched, stop = _audit_reads(session, entity_type)
    try:
        resp = await _post(client, headers, path)
    finally:
        stop()

    assert resp.status_code == 413
    assert "provenance report" in resp.json()["detail"]
    assert fetched == []
    assert rendered == []

    monkeypatch.setattr(resources, "PROVENANCE_MAX_ROWS", 2_000)
    monkeypatch.setattr(resources, "PROVENANCE_MAX_ROW_BYTES", 2 * resources.MiB)
    assert (await _post(client, headers, path)).status_code == 200  # the refusal left nothing behind


@pytest.mark.asyncio
async def test_a_project_export_renders_nothing_when_a_later_experiments_report_is_too_large(
    client, session, admin_user, headers, store, monkeypatch
):
    monkeypatch.setattr(resources, "PROVENANCE_MAX_ROWS", 40)
    rendered = _spy(monkeypatch, "render")
    await _seed(session, admin_user.organization_id)
    await _second_experiment(session, admin_user.organization_id)
    await _audit(session, "experiment", 2, rows=50)

    resp = await _post(client, headers, "/api/projects/1/export/data")

    assert resp.status_code == 413
    assert "experiment" in resp.json()["detail"]
    assert rendered == []


@pytest.mark.asyncio
async def test_a_project_export_includes_every_report_when_all_are_admitted(
    client, session, admin_user, headers, store
):
    await _seed(session, admin_user.organization_id)
    await _second_experiment(session, admin_user.organization_id)
    await _audit(session, "project", 1, rows=3)
    await _audit(session, "experiment", 2, rows=3)

    resp = await _post(client, headers, "/api/projects/1/export/data")

    assert resp.status_code == 200
    reports = [n for n in zipfile.ZipFile(io.BytesIO(resp.content)).namelist() if "/provenance/" in n]
    assert len([n for n in reports if "/experiments/" in n]) == 2
    assert len([n for n in reports if "/experiments/" not in n]) == 1
