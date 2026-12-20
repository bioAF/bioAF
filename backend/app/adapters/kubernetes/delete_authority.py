"""The one delete-authority rule for every managed workload (notebook sessions and cellxgene viewers).

A destructive operation (a delete, or a change that removes a listener) acts only on the cluster instance recorded
for the workload and only on objects proved its own by their recorded UIDs. Whatever the caller passes, the workload
is made strict here: an object that carries the workload's labels but no recorded UID is never deleted (it is
reported ``unrecorded``). Without a recorded cluster instance nothing is acted on: presence or absence on whatever
cluster the client reaches now proves nothing about the workload. Label-only verification belongs to discovery,
whose results the application records before anything acts on them.
"""

from __future__ import annotations

from typing import TypeVar

from pydantic import BaseModel

W = TypeVar("W", bound=BaseModel)

NO_RECORDED_CLUSTER = "no recorded cluster"


def delete_authority(workload: W) -> W | None:
    """``workload`` as a destructive operation may act under (strict), or None when no cluster instance is
    recorded for it (nothing may be read as absent or deleted)."""
    if not getattr(workload, "cluster_instance", None):
        return None
    return workload.model_copy(update={"strict": True})
