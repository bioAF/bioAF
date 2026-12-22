"""Save a Work Node's outputs and release its VM, one owner for both clouds (step 11, stage 6).

Stop is split at its durable boundaries. The Work Node BAL supplies the facts and effects: what the
bound instance is (``observe_instance``), the provider's output sync command (``output_sync_command``)
and a delete request (``delete_instance``). The storage BAL supplies listings, exact object
identities and digests. Everything else is decided here:

1. The VM is read first. One that is gone is never contacted; one whose identity or state cannot be
   read is kept (``state_unknown``).
2. ``/outputs`` is synced over the verified SSH connection, then inventoried on the node (regular
   files only, links never followed, ``/outputs`` itself never a link) and every file is matched to its
   stored copy by size and MD5 of that exact object version. A failed page, a missing or changed
   object, an unreadable file or an unverifiable digest leaves the save owed (``save_failed``) and the
   VM and its disk kept. A checked missing or empty ``/outputs`` is a verified empty save.
3. The verified inventory is committed before deletion is requested; deletion counts only once the
   provider confirms the original instance is gone (``delete_unconfirmed`` otherwise).

Verified per-file checks persist across attempts and are reused only while the source file's identity
and the stored object's version are unchanged.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

from app.adapters.work_nodes.node_ssh import (
    STOP_DELETE_UNCONFIRMED,
    STOP_SAVE_FAILED,
    STOP_STATE_UNKNOWN,
    NodeSyncError,
    run_node_command,
    sync_outputs_command,
)

logger = logging.getLogger("bioaf.work_nodes.stop")

OUTPUTS = "/outputs"
# One attempt: 45 minutes to resolve the target, sync, verify and commit the save, 5 more to release.
SAVE_BUDGET = timedelta(minutes=45)
ATTEMPT_BUDGET = timedelta(minutes=50)
COMMAND_TIMEOUT = 300
# Deletion confirmation: polls of the instance after the delete request.
DELETE_POLLS = 24
DELETE_POLL_INTERVAL = 5.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


# -- Node-side commands -------------------------------------------------------------------------------


# The node's own interpreter (Ubuntu's, a cloud-init dependency), never one a scientist's conda environment
# puts first on PATH.
NODE_PYTHON = "/usr/bin/python3"

_INVENTORY = r"""
import os, stat, sys
root = sys.argv[1]
out = sys.stdout.buffer
try:
    st = os.lstat(root)
except FileNotFoundError:
    out.write(b"missing\0"); sys.exit(0)
if stat.S_ISLNK(st.st_mode): sys.exit(3)
if not stat.S_ISDIR(st.st_mode): sys.exit(1)
out.write(b"present\0")
def walk(rel):
    path = os.path.join(root, rel) if rel else root
    with os.scandir(path) as entries:
        for e in sorted(entries, key=lambda x: x.name):
            r = os.path.join(rel, e.name) if rel else e.name
            s = e.stat(follow_symlinks=False)
            if stat.S_ISDIR(s.st_mode): walk(r)
            elif stat.S_ISREG(s.st_mode):
                out.write(("%d\t%d:%d\t%d\t%d\t" % (s.st_size, s.st_dev, s.st_ino, s.st_ctime_ns, s.st_mtime_ns)).encode())
                out.write(os.fsencode(r) + b"\0")
try:
    walk("")
except OSError:
    sys.exit(1)
"""

_DIGEST = r"""
import hashlib, os, stat, sys
root = sys.argv[1]
out = sys.stdout.buffer
for raw in sys.stdin.buffer.read().split(b"\0"):
    if not raw: continue
    rel = os.fsdecode(raw)
    fd = os.open(os.path.join(root, rel), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode): sys.exit(1)
        h = hashlib.md5()
        while True:
            chunk = os.read(fd, 8 << 20)
            if not chunk: break
            h.update(chunk)
    finally:
        os.close(fd)
    out.write(h.hexdigest().encode() + b"  " + raw + b"\0")
"""


def _python_command(program: str, root: str, python: str) -> str:
    from app.platform.shell_args import shell_join

    return shell_join([python, "-I", "-c", program, root])


def inventory_command(root: str = OUTPUTS, python: str = NODE_PYTHON) -> str:
    """List ``root``'s regular files as ``size<TAB>dev:inode<TAB>ctime<TAB>mtime<TAB>path`` records, NUL ended.

    Links are never followed (a link anywhere is skipped; ``root`` itself a link exits 3); a missing
    ``root`` prints ``missing``; an unreadable directory exits 1.
    """
    return _python_command(_INVENTORY, root, python)


def digest_command(root: str = OUTPUTS, python: str = NODE_PYTHON) -> str:
    """MD5 of each NUL-separated relative path read from stdin (opened without following links)."""
    return _python_command(_DIGEST, root, python)


@dataclass(frozen=True)
class SourceFile:
    path: str
    size: int
    ident: str  # device:inode:ctime:mtime, so an edit that restores the size or mtime is still seen


def parse_inventory(out: bytes) -> tuple[bool, list[SourceFile]]:
    """(present, files) from ``inventory_command`` output. Raises ValueError on malformed output."""
    records = out.split(b"\0")
    if records and records[-1] == b"":
        records = records[:-1]
    if not records or records[0] not in (b"missing", b"present"):
        raise ValueError("malformed inventory")
    if records[0] == b"missing":
        if len(records) != 1:
            raise ValueError("malformed inventory")
        return False, []
    files = []
    for record in records[1:]:
        parts = record.decode("utf-8", "surrogateescape").split("\t", 4)
        if len(parts) != 5 or not parts[0].isdigit() or not parts[4]:
            raise ValueError("malformed inventory record")
        size, devino, ctime, mtime, path = parts
        files.append(SourceFile(path=path, size=int(size), ident=f"{devino}:{ctime}:{mtime}"))
    return True, files


def parse_digests(out: bytes) -> dict[str, str]:
    digests = {}
    for record in out.split(b"\0"):
        if not record:
            continue
        line = record.decode("utf-8", "surrogateescape")
        hexdigest, sep, rest = line[:32], line[32:34], line[34:]
        if len(hexdigest) != 32 or sep not in ("  ", " *") or not rest:
            raise ValueError("malformed digest record")
        digests[rest] = hexdigest.lower()
    return digests


# -- Save and verify -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SavedFile:
    path: str
    uri: str
    size: int
    version: str
    md5: str
    method: str
    ident: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SaveResult:
    ok: bool
    reason: str | None = None
    files: tuple[SavedFile, ...] = ()
    present: bool = True
    detail: str | None = None

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)


class ClaimLost(Exception):
    """The Stop claim was taken over or ended: this worker must not issue more effects."""


@dataclass
class Progress:
    """Renews the Stop claim on progress (at most once a minute) and enforces the attempt's deadline."""

    renew: object = None  # async callable returning False when the claim is lost
    save_deadline: datetime = field(default_factory=lambda: _now() + SAVE_BUDGET)
    _last: datetime = field(default_factory=_now)

    async def tick(self) -> None:
        if _now() >= self.save_deadline:
            raise TimeoutError("save deadline")
        if self.renew is not None and _now() - self._last >= timedelta(minutes=1):
            if not await self.renew():  # type: ignore[operator]
                raise ClaimLost()
            self._last = _now()


async def save_and_verify(
    *,
    sync_command: str,
    address: str,
    sync_private_key: str,
    host_public_key: str,
    storage,
    prefix_uri: str,
    previous: dict | None = None,
    progress: Progress | None = None,
    root: str | None = None,
    python: str | None = None,
) -> SaveResult:
    """Sync ``root`` to ``prefix_uri`` and prove every regular file arrived intact (see module docstring)."""
    root = root or OUTPUTS
    python = python or NODE_PYTHON
    progress = progress or Progress()
    keys = {"sync_private_key": sync_private_key, "host_public_key": host_public_key}
    previous = previous or {}
    try:
        status, _ = await run_node_command(
            address, command=sync_outputs_command(sync_command, outputs=root), timeout=COMMAND_TIMEOUT, **keys
        )
        if status != 0:
            return SaveResult(False, STOP_SAVE_FAILED, detail=f"sync exited {status}")
        await progress.tick()
        status, out = await run_node_command(
            address, command=inventory_command(root, python), timeout=COMMAND_TIMEOUT, **keys
        )
        if status != 0:
            return SaveResult(False, STOP_SAVE_FAILED, detail=f"inventory exited {status}")
        present, sources = parse_inventory(out)
        if not sources:
            return SaveResult(True, present=present)
        stored = {}
        for obj in await storage.list_objects(prefix_uri):
            relative = obj.storage_uri[len(prefix_uri) :] if obj.storage_uri.startswith(prefix_uri) else None
            if relative:
                stored[relative] = obj
        identities = {}
        for source in sources:
            obj = stored.get(source.path)
            if obj is None:
                return SaveResult(False, STOP_SAVE_FAILED, detail="a file was not stored")
            identity = await storage.object_identity(obj.storage_uri)
            if identity.size_bytes != source.size:
                return SaveResult(False, STOP_SAVE_FAILED, detail="a stored file's size differs")
            identities[source.path] = identity
            await progress.tick()
        reusable = {
            s.path: previous[s.path]
            for s in sources
            if s.path in previous
            and previous[s.path].get("ident") == s.ident
            and previous[s.path].get("size") == s.size
            and previous[s.path].get("version") == identities[s.path].version
        }
        needed = [s.path for s in sources if s.path not in reusable]
        source_md5: dict[str, str] = {}
        if needed:
            stdin = b"".join(p.encode("utf-8", "surrogateescape") + b"\0" for p in needed)
            status, out = await run_node_command(
                address, command=digest_command(root, python), stdin=stdin, timeout=COMMAND_TIMEOUT, **keys
            )
            if status != 0:
                return SaveResult(False, STOP_SAVE_FAILED, detail=f"digest exited {status}")
            source_md5 = parse_digests(out)
        saved = []
        for source in sources:
            identity = identities[source.path]
            if source.path in reusable:
                check = reusable[source.path]
                saved.append(
                    SavedFile(
                        source.path,
                        identity.uri,
                        source.size,
                        identity.version,
                        check["md5"],
                        check["method"],
                        source.ident,
                    )
                )
                continue
            expected = source_md5.get(source.path)
            if not expected:
                return SaveResult(False, STOP_SAVE_FAILED, detail="a file could not be hashed on the node")
            if identity.native_md5:
                got, method = identity.native_md5, "native_md5"
            else:
                digest = await storage.stream_md5(identity, on_progress=lambda _n: progress.tick())
                got, method = digest.hex, "stream_md5"
            if got.lower() != expected:
                return SaveResult(False, STOP_SAVE_FAILED, detail="a stored file's bytes differ")
            saved.append(
                SavedFile(source.path, identity.uri, source.size, identity.version, expected, method, source.ident)
            )
            await progress.tick()
        return SaveResult(True, files=tuple(saved))
    except ClaimLost:
        raise
    except TimeoutError:
        return SaveResult(False, STOP_SAVE_FAILED, detail="the save did not finish within its deadline")
    except NodeSyncError as exc:
        return SaveResult(False, STOP_SAVE_FAILED, detail=type(exc).__name__)
    except ValueError as exc:
        return SaveResult(False, STOP_SAVE_FAILED, detail=str(exc))
    except Exception as exc:
        # A listing page, an identity or a digest read that failed: never an empty or verified save.
        logger.warning("Work node save verification failed: %s", type(exc).__name__)
        return SaveResult(False, STOP_SAVE_FAILED, detail=type(exc).__name__)


def verified_checks(result: SaveResult) -> dict:
    """The per-file checks a later attempt may reuse (keyed by relative path)."""
    return {
        f.path: {"ident": f.ident, "size": f.size, "version": f.version, "md5": f.md5, "method": f.method}
        for f in result.files
    }


__all__ = [
    "ClaimLost",
    "Progress",
    "STOP_DELETE_UNCONFIRMED",
    "STOP_SAVE_FAILED",
    "STOP_STATE_UNKNOWN",
    "SaveResult",
    "SavedFile",
    "SourceFile",
    "parse_digests",
    "parse_inventory",
    "save_and_verify",
    "verified_checks",
]


# -- Release -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class StopResult:
    """``stop_failure`` None: the VM is confirmed gone; ``files`` is the committed inventory to register."""

    stop_failure: str | None
    files: tuple[SavedFile, ...] = ()
    prefix: str = ""
    evidence_gap: str | None = None


@dataclass
class StopClaim:
    """The claim a Stop holds (its ``stop_claimed_at``), renewed on progress, and the attempt's deadlines."""

    session_factory: object
    node_id: int
    org_id: int
    held: datetime
    started_at: datetime = field(default_factory=_now)

    async def renew(self) -> bool:
        from app.services import work_node_records as records

        new = await records.renew_stop_claim(
            self.session_factory, node_id=self.node_id, org_id=self.org_id, held=self.held, now=_now()
        )
        if new is None:
            return False
        self.held = new  # type: ignore[assignment]
        return True

    async def store(self, state: dict) -> None:
        from app.services import work_node_records as records

        if not await records.write_stop_state(
            self.session_factory, node_id=self.node_id, org_id=self.org_id, held=self.held, state=state
        ):
            raise ClaimLost()


def _address(observation, sync_route: str | None) -> str | None:
    return observation.internal_address if sync_route == "private-v1" else observation.external_address


async def _confirm_gone(adapter, binding: dict) -> bool:
    import asyncio

    for _ in range(DELETE_POLLS):
        observation = await adapter.observe_instance(binding)
        if observation.state in ("absent", "terminated"):
            return True
        await asyncio.sleep(DELETE_POLL_INTERVAL)
    return False


async def release(node, *, adapter, storage, working_bucket: str, claim: StopClaim) -> StopResult:
    """Save then delete the node's bound VM and confirm it is gone (see module docstring)."""
    from app.platform.work_node_inventory import binding_of

    state = dict((node.provider_metadata or {}).get("stop") or {})
    prefix = storage.build_uri(working_bucket, f"sessions/{node.id}/outputs/") if working_bucket else ""
    binding = binding_of(node)
    if getattr(adapter, "is_local", False) is True:
        return StopResult(None, prefix=prefix)  # simulated nodes have no VM and nothing to save
    observation = await adapter.observe_instance(binding)
    if observation.state == "unknown" or (observation.state not in ("absent",) and not observation.identity_matches):
        return StopResult(STOP_STATE_UNKNOWN, prefix=prefix)
    committed = state.get("save") if (state.get("save") or {}).get("vm") == node.provider_instance_id else None
    if observation.state in ("absent", "terminated"):
        if committed:
            return StopResult(None, files=_files(committed), prefix=prefix)
        # Removed outside bioAF before a proven save: nothing is invented and nothing waits for it.
        logger.warning("Work node %s was removed before its outputs were proven saved", node.id)
        await claim.store({**state, "evidence_gap": "vm_removed_before_save", "evidence_gap_at": _now().isoformat()})
        return StopResult(None, prefix=prefix, evidence_gap="vm_removed_before_save")
    if observation.state == "stopping":
        return StopResult(STOP_DELETE_UNCONFIRMED, prefix=prefix)
    if observation.state != "running":
        return StopResult(STOP_STATE_UNKNOWN, prefix=prefix)
    # The VM is running: the scientist may have kept working, so any earlier save is saved again.
    address = _address(observation, node.sync_route)
    if not (working_bucket and address and node.sync_private_key and node.host_public_key):
        return StopResult(STOP_SAVE_FAILED, prefix=prefix)
    progress = Progress(renew=claim.renew, save_deadline=claim.started_at + SAVE_BUDGET)
    result = await save_and_verify(
        sync_command=adapter.output_sync_command(prefix),
        address=address,
        sync_private_key=node.sync_private_key,
        host_public_key=node.host_public_key,
        storage=storage,
        prefix_uri=prefix,
        previous=state.get("checks") or {},
        progress=progress,
    )
    if not result.ok:
        logger.warning("Work node %s: save not proven (%s); keeping the VM", node.id, result.detail)
        return StopResult(STOP_SAVE_FAILED, prefix=prefix)
    save = {
        "vm": node.provider_instance_id or node.gce_instance_name,
        "prefix": prefix,
        "count": len(result.files),
        "bytes": result.total_bytes,
        "present": result.present,
        "files": [f.to_dict() for f in result.files],
        "at": _now().isoformat(),
    }
    state = {**state, "save": save, "checks": verified_checks(result), "delete": "requested"}
    await claim.store(state)  # committed before deletion is authorized
    if not await claim.renew():
        raise ClaimLost()
    again = await adapter.observe_instance(binding)
    if not again.identity_matches or again.state not in ("running", "stopping"):
        return StopResult(STOP_STATE_UNKNOWN, prefix=prefix)
    await adapter.delete_instance(binding)
    if not await _confirm_gone(adapter, binding):
        return StopResult(STOP_DELETE_UNCONFIRMED, prefix=prefix)
    return StopResult(None, files=result.files, prefix=prefix)


def _files(save: dict) -> tuple[SavedFile, ...]:
    return tuple(SavedFile(**f) for f in save.get("files") or [])


# -- One attempt --------------------------------------------------------------------------------------


async def begin_attempt(node, claim: StopClaim, *, resuming: bool) -> dict:
    """The attempt this Stop runs: the interrupted one resumed (its original start, so its deadlines hold)
    when a successor takes over within its time, otherwise a new one with fresh time. Recorded under the
    claim before anything else happens."""
    import uuid

    from app.platform.work_node_journal import parse_time

    state = dict((node.provider_metadata or {}).get("stop") or {})
    current = dict(state.get("attempt") or {})
    started = parse_time(current.get("started_at")) if current else None
    if resuming and current and not current.get("finished") and started and _now() < started + ATTEMPT_BUDGET:
        attempt = {**current, "resumed": int(current.get("resumed") or 0) + 1}
        claim.started_at = started
    else:
        attempt = {"id": uuid.uuid4().hex, "started_at": _now().isoformat()}
        claim.started_at = _now()
    await claim.store({**state, "attempt": attempt})
    # Never assigned to the loaded row: the caller re-reads it, so no stale document is flushed later.
    return attempt


async def finish_attempt(session, node, attempt: dict) -> None:
    """Mark the attempt finished (in the caller's transaction, under its claim)."""
    import json

    from sqlalchemy import text

    await session.execute(
        text(
            "UPDATE compute_sessions SET provider_metadata = jsonb_set(COALESCE(provider_metadata, '{}'::jsonb), "
            "'{stop,attempt}', CAST(:attempt AS jsonb), true) WHERE id = :id AND organization_id = :org"
        ),
        {"attempt": json.dumps({**attempt, "finished": True}), "id": node.id, "org": node.organization_id},
    )
