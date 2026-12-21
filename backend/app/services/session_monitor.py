"""Idle session monitor background task.

Polls running notebook sessions, checks idle duration via last_activity_at
(or falls back to started_at), sends warnings before shutdown, and terminates
sessions that exceed the idle timeout.
"""

import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notebook_session import NotebookSession
from app.services.notebook_service import NotebookService
from app.services.event_bus import event_bus
from app.services.post_commit_events import defer_event
from app.services.event_types import SESSION_IDLE
from app.runtime import spawn_event

logger = logging.getLogger("bioaf.session_monitor")


class SessionMonitorService:
    @staticmethod
    async def poll_notebook_sessions(
        session: AsyncSession,
        idle_timeout_hours: int = 4,
        warning_minutes: int = 15,
    ) -> None:
        """Check running notebook sessions for idle timeout."""
        try:
            # Work Nodes ("ssh") are VMs with their own heartbeat cleanup that saves before deleting;
            # the notebook adapter cannot stop one, so this monitor must never mark one stopped.
            result = await session.execute(
                select(NotebookSession).where(
                    NotebookSession.status == "running",
                    NotebookSession.session_type != "ssh",
                )
            )
            running_sessions = list(result.scalars().all())

            now = datetime.now(timezone.utc)

            to_stop: list[NotebookSession] = []
            to_warn: list[NotebookSession] = []
            for ns in running_sessions:
                # Use last_activity_at if available, fall back to started_at
                last_active = ns.last_activity_at or ns.started_at
                if not last_active:
                    continue

                idle_hours = (now - last_active).total_seconds() / 3600
                warning_threshold_hours = idle_timeout_hours - (warning_minutes / 60)

                if idle_hours >= idle_timeout_hours:
                    to_stop.append(ns)
                elif idle_hours >= warning_threshold_hours:
                    to_warn.append(ns)

            # Warnings first: they write nothing, and an idle stop commits its save claim, so a
            # database failure during a stop never suppresses another session's warning.
            for ns in to_warn:
                await SessionMonitorService._send_idle_warning(session, ns, idle_timeout_hours)
            for ns in to_stop:
                await SessionMonitorService._terminate_idle_session(session, ns)

            await session.flush()
            await session.commit()

            if running_sessions:
                logger.info(
                    "Session monitor checked %d running sessions",
                    len(running_sessions),
                )

        except Exception as e:
            logger.error("Session monitor poll failed: %s", e)

    @staticmethod
    async def _terminate_idle_session(session: AsyncSession, ns: NotebookSession) -> None:
        """Terminate an idle session and notify the owner."""
        from app.adapters.registry import get_notebook_adapter

        logger.info("Terminating idle session %d (pod %s)", ns.id, ns.compute_job_ref)

        if ns.session_type == "headless":
            # A background execution is saved and released under its own identity (organization,
            # cluster instance, Pod UID) through its owner, never the interactive stop.
            from app.services.notebook_execution_service import NotebookExecutionService

            if not await NotebookExecutionService.stop_idle(session, ns):
                # Another worker holds the run, or it already finished: nothing was stopped, nothing is announced.
                return
        else:
            # The same save, registration and release as Stop (never a bare terminate).
            from app.services.notebook_lifecycle import request_stop

            # The idle stop's intent (decided from the current row) is committed before any remote work; a
            # workload that changed meanwhile gets none, and nothing is announced.
            # Only while its selection still holds (still running, not failed or blocked meanwhile): anything
            # else (an explicit Stop that got there first included) is not this scheduler's, and nothing is
            # settled or announced.
            if await request_stop(session, ns, idle_from=("running",)) != "stopped":
                return
            await NotebookService.terminate_and_save_outputs(
                session, ns, adapter=get_notebook_adapter(), session_id_arg=str(ns.id)
            )

        try:
            defer_event(
                session,
                SESSION_IDLE,
                {
                    "event_type": SESSION_IDLE,
                    "org_id": ns.organization_id,
                    "user_id": ns.user_id,
                    "target_user_id": ns.user_id,
                    "entity_type": "notebook_session",
                    "entity_id": ns.id,
                    "title": "Notebook session auto-stopped due to inactivity",
                    "message": (f"Your {ns.session_type} session was stopped after exceeding the idle timeout"),
                    "summary": f"Notebook session {ns.id} auto-stopped",
                },
            )
        except Exception as e:
            logger.warning("Failed to emit idle session event: %s", e)

    @staticmethod
    async def _send_idle_warning(
        session: AsyncSession,
        ns: NotebookSession,
        idle_timeout_hours: int,
    ) -> None:
        """Send a warning notification that the session will be terminated soon."""
        try:
            spawn_event(
                event_bus.emit(
                    SESSION_IDLE,
                    {
                        "event_type": SESSION_IDLE,
                        "org_id": ns.organization_id,
                        "user_id": ns.user_id,
                        "target_user_id": ns.user_id,
                        "entity_type": "notebook_session",
                        "entity_id": ns.id,
                        "title": "Notebook session will be stopped soon",
                        "message": (
                            f"Your {ns.session_type} session will be stopped "
                            f"due to inactivity. Use the session or save your "
                            f"work to prevent data loss."
                        ),
                        "summary": f"Idle warning for session {ns.id}",
                    },
                ),
                event_type=SESSION_IDLE,
            )
            logger.info("Sent idle warning for session %d", ns.id)
        except Exception as e:
            logger.warning("Failed to send idle warning for session %d: %s", ns.id, e)
