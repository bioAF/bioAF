"""A Stop as the application performs it, for tests that drive the lifecycle directly: the intent is recorded
from the current row (``notebook_lifecycle.request_stop``), then its recorded obligation is settled."""

from __future__ import annotations


async def stop_and_settle(db, ns, *, adapter, **kwargs):
    from app.services.notebook_lifecycle import request_stop
    from app.services.notebook_service import NotebookService

    await request_stop(db, ns)
    return await NotebookService.terminate_and_save_outputs(db, ns, adapter=adapter, explicit=True, **kwargs)


async def stop_and_verify(db, ns, adapter, **kwargs):
    from app.services.notebook_lifecycle import request_stop
    from app.services.notebook_service import terminate_verified

    await request_stop(db, ns)
    return await terminate_verified(db, ns, adapter, **kwargs)
