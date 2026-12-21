"""The one authority rule for every managed workload (notebook sessions, headless runs and cellxgene viewers).

Anything that acts on a workload's objects, rather than reading them for discovery, acts only under
``workload_authority``: a delete, a change that removes a listener, and every command run in a Pod (a save, a
listing, a manual sync, a final commit). It acts only on the cluster instance recorded for the workload and only on
objects proved its own by their recorded UIDs. Whatever the caller passes, the workload is made strict here: an
object that carries the workload's labels but no recorded UID is never deleted (it is reported ``unrecorded``) and
never receives a command. Without a recorded cluster instance nothing is acted on: presence or absence on whatever
cluster the client reaches now proves nothing about the workload. A command additionally needs the live Pod read as
``owned`` under the authorized workload, which under the strict rule means its recorded Pod UID (``exec_target``).
Label-only verification belongs to discovery, whose results the application records before anything acts on them.
"""

from __future__ import annotations

from typing import TypeVar

from pydantic import BaseModel

W = TypeVar("W", bound=BaseModel)

NO_RECORDED_CLUSTER = "no recorded cluster"
NO_VERIFIED_WORKLOAD = "no verified workload"
NO_RECORDED_POD = "no recorded Pod UID"


def workload_authority(workload: W | None) -> W | None:
    """``workload`` as an action may act under (strict), or None when there is no workload or no cluster instance is
    recorded for it (nothing may be read as absent, deleted, changed or sent a command)."""
    if workload is None or not getattr(workload, "cluster_instance", None):
        return None
    return workload.model_copy(update={"strict": True})


def exec_target(workload: W | None) -> tuple[W | None, str]:
    """``(workload, why not)``: the authorized workload a Pod command may be addressed through (its recorded cluster
    and Pod UID; the caller still reads the live Pod as ``owned`` under it before every command), or None and the
    reason no command may run."""
    if workload is None:
        return None, NO_VERIFIED_WORKLOAD
    authorized = workload_authority(workload)
    if authorized is None:
        return None, NO_RECORDED_CLUSTER
    if not getattr(authorized, "pod_uid", None):
        return None, NO_RECORDED_POD
    return authorized, ""
