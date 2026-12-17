"""The one way a Pipeline Run leaves running or pending: an atomic, conditional transition.

User cancellation and the monitor's completion, failure and unschedulable outcomes can race for the
same run (the monitor reads a run as running, a user cancels and commits, then the monitor gets a
stale terminal status). Each owner claims the transition with one ``UPDATE ... WHERE status IN
(running, pending)``. PostgreSQL re-checks that condition against the latest committed row (and waits
for a concurrent claim to commit), so exactly one claim succeeds. Only the winner performs terminal
effects: capture, cancellation of the Job, output collection, registration, audit and events. The
loser's run object is refreshed to the winner's state and it does nothing.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.models.pipeline_run import PipelineRun

ACTIVE_STATES = ("running", "pending")


async def claim_terminal(session: AsyncSession, run: PipelineRun, status: str) -> bool:
    """Move ``run`` from running or pending to ``status``. True when this caller won the transition."""
    now = datetime.now(timezone.utc)
    result = await session.execute(
        update(PipelineRun)
        .where(PipelineRun.id == run.id, PipelineRun.status.in_(ACTIVE_STATES))
        .values(status=status, completed_at=now)
        .returning(PipelineRun.id)
        .execution_options(synchronize_session=False)
    )
    if result.scalar_one_or_none() is None:
        await session.refresh(run, ["status", "completed_at"])
        return False
    set_committed_value(run, "status", status)
    set_committed_value(run, "completed_at", now)
    claimed_runs(session).add(run.id)
    return True


def claimed_runs(session: AsyncSession) -> set[int]:
    """The runs whose terminal transition this session won (until the caller clears it)."""
    return session.sync_session.info.setdefault(_CLAIMED_KEY, set())


_CLAIMED_KEY = "bioaf.claimed_terminal_runs"
