"""A real Nextflow trace, through the adapter's parser, into Pipeline Process rows and run progress.

The grouping rules are the existing ones: rows grouped by task id (name when there is none), the
highest attempt is the task's final state, parallel tasks of one process count separately, cached
tasks count toward the percentage, retries are recorded. What a trace cannot do is corrupt the
database: a non-finite or out-of-range metric is recorded as unknown, and a row whose name, task id
or status cannot be stored is left out, so a bad artifact leaves the completion transaction usable.

The current GCP behavior for a failed task's exit code is pinned: the trace parser does not carry
``exit`` into ``ProcessInfo``, so a task killed with 143 is classified ``task_error``, not
preemption. Changing that classification is a separate decision.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.adapters.compute.kubernetes import KubernetesComputeProvider, _job_progress_from_dict
from app.models.experiment import Experiment
from app.models.pipeline_process import PipelineProcess
from app.models.pipeline_run import PipelineRun
from app.services.pipeline_monitor_service import PipelineMonitorService

pytestmark = pytest.mark.asyncio

JOB = "bioaf-pipeline-91-1765700000"
HEADER = "task_id\thash\tnative_id\tname\tstatus\texit\tsubmit\tduration\trealtime\t%cpu\tpeak_rss\tattempt\n"


def _row(task_id, name, status, *, exit_code="0", realtime="10s", cpu="100.0%", rss="1 GB", attempt="1"):
    return f"{task_id}\tab/cd\tnf-{task_id}\t{name}\t{status}\t{exit_code}\t-\t-\t{realtime}\t{cpu}\t{rss}\t{attempt}\n"


@pytest_asyncio.fixture
async def run(session, admin_user):
    exp = Experiment(organization_id=admin_user.organization_id, name="Trace Exp", status="processing")
    session.add(exp)
    await session.flush()
    r = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        pipeline_name="nf-core/rnaseq",
        status="running",
        compute_job_ref=JOB,
        k8s_job_name=JOB,
    )
    session.add(r)
    await session.flush()
    await session.commit()
    return await _load(session, r.id)


async def _load(session, run_id: int) -> PipelineRun:
    """The run as the monitor loads it: with its process rows."""
    result = await session.execute(
        select(PipelineRun)
        .options(selectinload(PipelineRun.processes))
        .where(PipelineRun.id == run_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


def _compute_for(trace: str):
    compute = MagicMock()
    progress = _job_progress_from_dict(KubernetesComputeProvider._parse_trace_to_progress(trace))
    compute.get_job_progress = AsyncMock(return_value=progress)
    return compute


async def _rows(session, run_id):
    result = await session.execute(
        select(PipelineProcess).where(PipelineProcess.pipeline_run_id == run_id).order_by(PipelineProcess.task_id)
    )
    return list(result.scalars().all())


async def test_a_real_trace_is_grouped_by_task_into_rows_and_progress(session, run):
    trace = HEADER + "".join(
        [
            _row("1", "FASTQC (s1)", "FAILED", exit_code="143", attempt="1"),
            _row("1", "FASTQC (s1)", "COMPLETED", attempt="2"),  # a retry of the same task
            _row("2", "MTX_TO_H5AD (a)", "COMPLETED"),  # parallel tasks of one process
            _row("3", "MTX_TO_H5AD (a)", "COMPLETED"),
            _row("4", "STAR (s1)", "CACHED"),
            _row("5", "MULTIQC", "FAILED", exit_code="1"),
        ]
    )
    await PipelineMonitorService._populate_progress(session, run, _compute_for(trace))
    await session.commit()

    assert run.progress_json == {
        "total_processes": 5,
        "completed": 3,
        "running": 0,
        "failed": 1,
        "cached": 1,
        "percent_complete": 80.0,
        "retries": [{"name": "FASTQC (s1)", "attempts": 2}],
    }
    rows = await _rows(session, run.id)
    assert [(r.task_id, r.process_name, r.status) for r in rows] == [
        ("1", "FASTQC (s1)", "completed"),
        ("2", "MTX_TO_H5AD (a)", "completed"),
        ("3", "MTX_TO_H5AD (a)", "completed"),
        ("4", "STAR (s1)", "cached"),
        ("5", "MULTIQC", "failed"),
    ]
    assert float(rows[0].memory_peak_gb) == 1.0 and rows[0].duration_seconds == 10


async def test_repeated_processing_does_not_duplicate_rows(session, run):
    trace = HEADER + _row("1", "FASTQC (s1)", "COMPLETED") + _row("2", "STAR (s1)", "COMPLETED")
    for _ in range(2):
        run = await _load(session, run.id)
        await PipelineMonitorService._populate_progress(session, run, _compute_for(trace))
        await session.commit()
    assert len(await _rows(session, run.id)) == 2


@pytest.mark.parametrize(
    "fields",
    [
        {"cpu": "nan%"},
        {"cpu": "inf"},
        {"cpu": "1e12%"},
        {"rss": "1e15 GB"},
        {"rss": "-3 GB"},
        {"realtime": "99999999999s"},
    ],
)
async def test_a_metric_that_cannot_be_stored_is_recorded_as_unknown(session, run, fields):
    trace = HEADER + _row("1", "FASTQC (s1)", "COMPLETED", **fields) + _row("2", "STAR (s1)", "COMPLETED")
    await PipelineMonitorService._populate_progress(session, run, _compute_for(trace))
    await session.commit()  # the completion transaction is still usable
    rows = await _rows(session, run.id)
    assert [r.task_id for r in rows] == ["1", "2"]
    assert run.progress_json["percent_complete"] == 100.0


@pytest.mark.parametrize(
    "bad_row",
    [
        _row("1", "X" * 300, "COMPLETED"),  # name longer than the column
        _row("1" * 150, "FASTQC (s1)", "COMPLETED"),  # task id longer than the column
        _row("1", "FASTQC (s1)", "S" * 40),  # a status that is no Nextflow status
        "\tab/cd\tnf-x\t\tCOMPLETED\t0\t-\t-\t10s\t100.0%\t1 GB\t1\n",  # no name and no task id
    ],
)
async def test_a_row_that_cannot_be_stored_is_left_out(session, run, bad_row):
    trace = HEADER + bad_row + _row("2", "STAR (s1)", "COMPLETED")
    await PipelineMonitorService._populate_progress(session, run, _compute_for(trace))
    await session.commit()
    rows = await _rows(session, run.id)
    assert [(r.task_id, r.process_name) for r in rows] == [("2", "STAR (s1)")]
    assert run.progress_json["total_processes"] == 1


async def test_a_trace_with_no_usable_rows_keeps_the_last_valid_progress(session, run):
    run.progress_json = {
        "total_processes": 2,
        "completed": 1,
        "running": 1,
        "failed": 0,
        "cached": 0,
        "percent_complete": 50.0,
    }
    trace = HEADER + _row("1", "X" * 300, "COMPLETED")
    await PipelineMonitorService._populate_progress(session, run, _compute_for(trace))
    await session.commit()
    assert run.progress_json["percent_complete"] == 50.0
    assert await _rows(session, run.id) == []


async def test_gcp_behavior_pinned_a_143_task_exit_is_not_carried_into_the_process(session, run):
    trace = HEADER + _row("1", "STAR (s1)", "FAILED", exit_code="143")
    compute = _compute_for(trace)
    progress = await compute.get_job_progress(JOB)
    assert progress.processes[0].exit_code is None

    await PipelineMonitorService._populate_progress(session, run, compute)
    await session.flush()
    status = MagicMock(termination_reasons=[])
    await PipelineMonitorService._classify_failure(session, run, status)
    assert run.failure_reason == "task_error"


@pytest.mark.parametrize(
    "bad_row",
    [
        _row("1", "FAST\x00QC (s1)", "COMPLETED"),  # PostgreSQL text cannot hold NUL
        _row("1", "FASTQC (s1)", "COMPLETED", cpu="99999999.999%"),  # rounds to 10^8 in Numeric(10,2)
        _row("1", "FASTQC (s1)", "COMPLETED", rss="99999999.996 GB"),
    ],
)
async def test_values_that_pass_python_checks_but_not_postgres_never_abort_the_session(session, run, bad_row):
    run.progress_json = {
        "total_processes": 1,
        "completed": 0,
        "running": 1,
        "failed": 0,
        "cached": 0,
        "percent_complete": 0.0,
    }
    await session.commit()
    run = await _load(session, run.id)
    trace = HEADER + bad_row + _row("2", "STAR (s1)", "COMPLETED")
    await PipelineMonitorService._populate_progress(session, run, _compute_for(trace))
    await session.commit()  # the session is still usable
    rows = await _rows(session, run.id)
    assert "STAR (s1)" in [r.process_name for r in rows]
    assert all("\x00" not in r.process_name for r in rows)


async def test_a_failed_progress_write_keeps_the_last_valid_progress_and_the_session(session, run, monkeypatch):
    """Whatever slips past validation, the progress write is isolated: prior progress survives."""
    prior = {"total_processes": 2, "completed": 1, "running": 1, "failed": 0, "cached": 0, "percent_complete": 50.0}
    run.progress_json = prior
    await session.commit()
    run = await _load(session, run.id)
    from app.services import pipeline_monitor_service

    monkeypatch.setattr(pipeline_monitor_service, "_storable_process", lambda p: p)  # validation bypassed
    trace = HEADER + _row("1", "X" * 300, "COMPLETED")
    await PipelineMonitorService._populate_progress(session, run, _compute_for(trace))
    await session.commit()
    run = await _load(session, run.id)
    assert run.progress_json == prior
    assert await _rows(session, run.id) == []


async def test_one_runs_database_failure_does_not_stop_the_other_runs_committing(session, admin_user, run):
    """The monitor shares one transaction across runs; each run's work is isolated from the others."""
    from sqlalchemy import text

    other = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=run.experiment_id,
        pipeline_name="nf-core/rnaseq",
        status="running",
        compute_job_ref="bioaf-pipeline-92-1765700000",
        k8s_job_name="bioaf-pipeline-92-1765700000",
    )
    session.add(other)
    await session.commit()
    other_id, broken_id = other.id, run.id

    async def sync(sess, r):
        if r.id == broken_id:
            await sess.execute(text("SELECT 1/0"))  # a database error inside one run's work
        r.error_message = "synced"

    from unittest.mock import patch

    with patch.object(PipelineMonitorService, "_sync_single_run", staticmethod(sync)):
        await PipelineMonitorService.sync_run_statuses(session)

    refreshed = (await session.execute(select(PipelineRun).where(PipelineRun.id == other_id))).scalar_one()
    await session.refresh(refreshed)
    assert refreshed.error_message == "synced"
