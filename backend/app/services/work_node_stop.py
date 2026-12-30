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

import asyncio
import re
import logging
from dataclasses import asdict, dataclass, field, replace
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
# Files whose bytes must be streamed back and are larger than this are proved in ranges of this size, so a
# single large file makes progress across attempts.
RANGE_BYTES = 64 * 1024 * 1024
# The smallest range a repeatedly slow range proof is subdivided to.
MIN_RANGE_BYTES = 1024 * 1024
# One attempt: 45 minutes to resolve the target, sync, verify and commit the save, 5 more to release.
SAVE_BUDGET = timedelta(minutes=45)
ATTEMPT_BUDGET = timedelta(minutes=50)
COMMAND_TIMEOUT = 300
# The longest one storage read (a listing page set, an identity) may take within a Stop.
STORAGE_TIMEOUT = 120

# The deadline the current Stop phase runs to (the save's budget while saving, the attempt's otherwise) is the
# operation's one deadline (``work_node_records.until``): every remote wait and database write is capped by what
# remains of it, and a copy whose own timeout cannot fit is not started.


def _bounded(timeout: float) -> float:
    """``timeout`` capped by the current phase's remaining time; TimeoutError when none remains."""
    from app.services import work_node_records as records

    return records.bounded(timeout)


async def _call(seconds: float, awaitable):
    """``awaitable`` within ``seconds``, capped by the phase: the earlier of the two is its whole deadline, the
    journal writes of the read it makes included."""
    from app.services import work_node_records as records

    limit = _bounded(seconds)
    with records.within(limit):
        return await asyncio.wait_for(awaitable, timeout=limit)


def _copy_fits() -> bool:
    """Whether a wrapped copy's full timeout (plus its grace and reply) still fits in the current phase."""
    from app.services import work_node_copy, work_node_records as records

    left = records.remaining()
    need = work_node_copy.COPY_TIMEOUT + work_node_copy.TERMINATE_GRACE + 30
    return left is None or left >= need


# Deletion confirmation: polls of the instance after the delete request.
DELETE_POLLS = 24
DELETE_POLL_INTERVAL = 5.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


# -- Node-side commands -------------------------------------------------------------------------------


# The node's own interpreter (Ubuntu's, a cloud-init dependency), never one a scientist's conda environment
# puts first on PATH.
NODE_PYTHON = "/usr/bin/python3"

# The one way node programs reach a file under the outputs root: the boot identity and an open of every path
# component beneath the root without following links (shared by inventory, digests, range reads and copies).
_NODE_FILE_ACCESS = r"""
def boot():
    try:
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip() or "-"
    except OSError:
        return "-"
def open_beneath(root, rel, flags=os.O_RDONLY):
    # Every component is opened relative to the last, never following a link: a directory swapped for a
    # link after the inventory cannot lead outside the tree.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parts = rel.split("/")
        for part in parts[:-1]:
            nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nfd
        return os.open(parts[-1], flags | os.O_NOFOLLOW, dir_fd=fd)
    finally:
        os.close(fd)
"""


_INVENTORY = r"""
import os, stat, sys
root = sys.argv[1]
out = sys.stdout.buffer

#ACCESS#
try:
    st = os.lstat(root)
except FileNotFoundError:
    out.write(b"missing\0"); sys.exit(0)
if stat.S_ISLNK(st.st_mode): sys.exit(3)
if not stat.S_ISDIR(st.st_mode): sys.exit(1)
out.write(b"present\0")
BOOT = boot()
def walk(dirfd, rel):
    with os.scandir(dirfd) as entries:
        for e in sorted(entries, key=lambda x: x.name):
            r = os.path.join(rel, e.name) if rel else e.name
            s = e.stat(follow_symlinks=False)
            if stat.S_ISDIR(s.st_mode):
                sub = os.open(e.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dirfd)
                try:
                    walk(sub, r)
                finally:
                    os.close(sub)
            elif stat.S_ISREG(s.st_mode):
                out.write(("%d\t%s\t%d:%d\t%d\t%d\t" % (s.st_size, BOOT, s.st_dev, s.st_ino, s.st_ctime_ns, s.st_mtime_ns)).encode())
                out.write(os.fsencode(r) + b"\0")
try:
    top = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        walk(top, "")
    finally:
        os.close(top)
except OSError:
    sys.exit(1)
"""

_DIGEST = r"""
import hashlib, os, stat, sys
root = sys.argv[1]
out = sys.stdout.buffer

#ACCESS#
for raw in sys.stdin.buffer.read().split(b"\0"):
    if not raw: continue
    rel = os.fsdecode(raw)
    fd = open_beneath(root, rel)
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


_RANGE_DIGEST = r"""
import hashlib, os, stat, sys
root, rel, ident, offset, length = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5])
#ACCESS#
fd = open_beneath(root, rel)
BOOT = boot()
def current():
    s = os.fstat(fd)
    return "%s:%d:%d:%d:%d" % (BOOT, s.st_dev, s.st_ino, s.st_ctime_ns, s.st_mtime_ns), s
now, st = current()
if not stat.S_ISREG(st.st_mode) or now != ident: sys.exit(4)
os.lseek(fd, offset, os.SEEK_SET)
h = hashlib.sha256(); left = length
while left:
    chunk = os.read(fd, min(left, 8 << 20))
    if not chunk: sys.exit(5)
    h.update(chunk); left -= len(chunk)
if current()[0] != ident: sys.exit(4)
sys.stdout.write(h.hexdigest())
"""


def range_digest_command(rel: str, ident: str, offset: int, length: int, root: str, python: str) -> str:
    """SHA-256 of one byte range of ``rel``, refused (exit 4) unless the file is still ``ident``."""
    from app.platform.shell_args import shell_join

    return shell_join([python, "-I", "-c", _RANGE_DIGEST, root, rel, ident, str(offset), str(length)])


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
    ident: str  # boot:device:inode:ctime:mtime, so an edit (or a reboot) that restores size or mtime is seen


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
        parts = record.decode("utf-8", "surrogateescape").split("\t", 5)
        if len(parts) != 6 or not parts[0].isdigit() or not parts[5]:
            raise ValueError("malformed inventory record")
        size, boot, devino, ctime, mtime, path = parts
        # The boot is part of the identity: after a reboot a file's inode and times prove nothing.
        files.append(SourceFile(path=path, size=int(size), ident=f"{boot}:{devino}:{ctime}:{mtime}"))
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
    # Every check proved so far (complete or not), for a later attempt to reuse.
    checks: dict = field(default_factory=dict)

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
    # Persists checks proved so far (called at most once a minute, and once at the end).
    checkpoint: object = None
    _last: datetime = field(default_factory=_now)
    _saved: datetime = field(default_factory=_now)

    async def save(self, checks: dict, *, force: bool = False) -> None:
        if self.checkpoint is None or not (force or _now() - self._saved >= timedelta(minutes=1)):
            return
        result = self.checkpoint(checks)  # type: ignore[operator]
        if hasattr(result, "__await__"):
            await result
        self._saved = _now()

    @property
    def last_renewed(self) -> datetime:
        """When the claim was last renewed through this progress (or the progress began)."""
        return self._last

    async def tick(self) -> None:
        if _now() >= self.save_deadline:
            raise TimeoutError("save deadline")
        if self.renew is not None and _now() - self._last >= RENEW_INTERVAL:
            if not await self.renew():  # type: ignore[operator]
                raise ClaimLost()
            self._last = _now()


async def save_and_verify(
    *,
    sync_command: str | None,
    address: str,
    sync_private_key: str,
    host_public_key: str,
    storage,
    prefix_uri: str,
    previous: dict | None = None,
    progress: Progress | None = None,
    root: str | None = None,
    python: str | None = None,
    locations: dict[str, str] | None = None,
    partial: bool = False,
) -> SaveResult:
    """Sync ``root`` to ``prefix_uri`` and prove every regular file arrived intact (see module docstring).

    ``sync_command`` None: the copies already ran (the recovery path). ``locations``: where each file's copy
    is (relative path -> URI) instead of below ``prefix_uri``; a file with no location was not stored.
    ``partial``: files with no copy are skipped rather than ending the check, so every stored copy is still
    proved (and its check kept for a later attempt); the result is not ok while any file has no copy.
    """
    root = root or OUTPUTS
    python = python or NODE_PYTHON
    progress = progress or Progress()
    keys = {"sync_private_key": sync_private_key, "host_public_key": host_public_key}
    previous = previous or {}
    try:
        if sync_command is not None:
            status, _ = await run_node_command(
                address,
                command=sync_outputs_command(sync_command, outputs=root),
                timeout=_bounded(COMMAND_TIMEOUT),
                **keys,
            )
            if status != 0:
                return SaveResult(False, STOP_SAVE_FAILED, detail=f"sync exited {status}")
            await progress.tick()
        status, out = await run_node_command(
            address, command=inventory_command(root, python), timeout=_bounded(COMMAND_TIMEOUT), **keys
        )
        if status != 0:
            return SaveResult(False, STOP_SAVE_FAILED, detail=f"inventory exited {status}")
        present, sources = parse_inventory(out)
        if not sources:
            return SaveResult(True, present=present)
        if locations is None:
            locations = {}
            for obj in await asyncio.wait_for(storage.list_objects(prefix_uri), timeout=_bounded(STORAGE_TIMEOUT)):
                relative = obj.storage_uri[len(prefix_uri) :] if obj.storage_uri.startswith(prefix_uri) else None
                if relative:
                    locations[relative] = obj.storage_uri
        identities = {}
        missing = [x.path for x in sources if x.path not in locations]
        if missing and not partial:
            return SaveResult(False, STOP_SAVE_FAILED, detail="a file was not stored")
        sources = [x for x in sources if x.path in locations]
        for source in sources:
            uri = locations[source.path]
            identity = await asyncio.wait_for(storage.object_identity(uri), timeout=_bounded(STORAGE_TIMEOUT))
            if identity.size_bytes != source.size:
                if not partial:
                    return SaveResult(False, STOP_SAVE_FAILED, detail="a stored file's size differs")
                missing.append(source.path)  # this copy is not the file: another one is owed
                continue
            identities[source.path] = identity
            await progress.tick()
        sources = [x for x in sources if x.path in identities]
        checks: dict = {}
        for path, check in previous.items():
            source = next((x for x in sources if x.path == path), None)
            if (
                source is not None
                and check.get("ident") == source.ident
                and check.get("size") == source.size
                and check.get("uri") == identities[path].uri
                and check.get("version") == identities[path].version
            ):
                reusable = reusable_proof(check, source.size)
                if reusable is not None:
                    checks[path] = reusable  # still the same bytes on both sides, and well-formed proof
        saved: list[SavedFile] = []
        whole = [
            s.path
            for s in sources
            if not (checks.get(s.path) or {}).get("md5") and not _range_mode(s, identities[s.path], checks.get(s.path))
        ]
        source_md5: dict[str, str] = {}
        if whole:
            stdin = b"".join(p.encode("utf-8", "surrogateescape") + b"\0" for p in whole)
            try:
                status, out = await run_node_command(
                    address,
                    command=digest_command(root, python),
                    stdin=stdin,
                    timeout=_bounded(COMMAND_TIMEOUT),
                    **keys,
                )
            except (NodeSyncError, TimeoutError):
                status, out = -1, b""
            if status != 0:
                # The whole-file digests did not finish: each of these files is proved in ranges from now on,
                # recorded before returning, so the next attempt makes progress instead of repeating this.
                for path in whole:
                    checks[path] = {
                        "ident": next(x.ident for x in sources if x.path == path),
                        "size": identities[path].size_bytes,
                        "uri": identities[path].uri,
                        "version": identities[path].version,
                        "ranges": [],
                    }
                await progress.save(checks, force=True)
                return SaveResult(
                    False, STOP_SAVE_FAILED, detail="the whole-file digests did not finish", checks=checks
                )
            source_md5 = parse_digests(out)
        current = None
        try:
            for source in sources:
                current = source
                identity = identities[source.path]
                check = checks.get(source.path) or {}
                if check.get("md5"):
                    saved.append(_saved(source, identity, check))
                    continue
                if _range_mode(source, identity, check):
                    check = await _prove_ranges(
                        source,
                        identity,
                        check,
                        address=address,
                        keys=keys,
                        storage=storage,
                        root=root,
                        python=python,
                        progress=progress,
                        checks=checks,
                    )
                    if check is None:
                        if partial:  # this copy is not the file: another one is owed, the rest still proved
                            checks.pop(source.path, None)
                            missing.append(source.path)
                            continue
                        return SaveResult(
                            False, STOP_SAVE_FAILED, detail="a range of a stored file differs", checks=checks
                        )
                    checks[source.path] = check
                    saved.append(_saved(source, identity, check))
                    continue
                expected = source_md5.get(source.path)
                if not expected:
                    return SaveResult(
                        False, STOP_SAVE_FAILED, detail="a file could not be hashed on the node", checks=checks
                    )
                if identity.native_md5:
                    got, method = identity.native_md5, "native_md5"
                else:
                    # The whole stream within the phase's remaining time (a cut-off is the deadline's TimeoutError).
                    digest = await asyncio.wait_for(
                        storage.stream_md5(identity, on_progress=lambda _n: progress.tick()),
                        timeout=_bounded(SAVE_BUDGET.total_seconds()),
                    )
                    got, method = digest.hex, "stream_md5"
                if got.lower() != expected:
                    if partial:
                        checks.pop(source.path, None)
                        missing.append(source.path)
                        continue
                    return SaveResult(False, STOP_SAVE_FAILED, detail="a stored file's bytes differ", checks=checks)
                checks[source.path] = {
                    "ident": source.ident,
                    "size": source.size,
                    "uri": identity.uri,
                    "version": identity.version,
                    "md5": expected,
                    "method": method,
                }
                saved.append(_saved(source, identity, checks[source.path]))
                await progress.save(checks)
                await progress.tick()
        except TimeoutError:
            if current is not None and current.path not in checks:
                # A whole-file check cut off by the deadline is proved in ranges next time, native digest or not.
                checks[current.path] = {
                    "ident": current.ident,
                    "size": current.size,
                    "uri": identities[current.path].uri,
                    "version": identities[current.path].version,
                    "ranges": [],
                }
            await progress.save(checks, force=True)
            return SaveResult(
                False, STOP_SAVE_FAILED, detail="the save did not finish within its deadline", checks=checks
            )
        await progress.save(checks, force=True)
        if missing:
            return SaveResult(False, STOP_SAVE_FAILED, detail="a file was not stored", checks=checks)
        return SaveResult(True, files=tuple(saved), checks=checks)
    except ClaimLost:
        raise
    except TimeoutError:
        # Cut off before any new proof: the earlier checks still stand (each is re-matched before reuse).
        return SaveResult(
            False, STOP_SAVE_FAILED, detail="the save did not finish within its deadline", checks=dict(previous)
        )
    except NodeSyncError as exc:
        return SaveResult(False, STOP_SAVE_FAILED, detail=type(exc).__name__)
    except ValueError as exc:
        return SaveResult(False, STOP_SAVE_FAILED, detail=str(exc))
    except Exception as exc:
        # A listing page, an identity or a digest read that failed: never an empty or verified save.
        logger.warning("Work node save verification failed: %s", type(exc).__name__)
        return SaveResult(False, STOP_SAVE_FAILED, detail=type(exc).__name__)


def verified_checks(result: SaveResult) -> dict:
    """The per-file checks a later attempt may reuse (keyed by relative path), complete or partial."""
    return dict(result.checks)


_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX32 = re.compile(r"[0-9a-f]{32}")
_DIGEST_METHODS = ("native_md5", "stream_md5")


def proven_ranges(check: dict | None, size: int) -> list[list]:
    """The one rule for persisted range proof: the longest prefix of ``check``'s ranges that are each
    ``[offset, length, sha256-hex]``, ordered from 0, contiguous, of positive length and inside ``size``.
    Anything after the first malformed range is discarded (re-proved), never trusted."""
    out: list[list] = []
    expected = 0
    for r in (check or {}).get("ranges") or []:
        if not (isinstance(r, (list, tuple)) and len(r) == 3):
            break
        offset, length, digest = r
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (offset, length)):
            break
        if offset != expected or length <= 0 or offset + length > size:
            break
        if not (isinstance(digest, str) and _HEX64.fullmatch(digest)):
            break
        out.append([offset, length, digest])
        expected += length
    return out


def range_proof_complete(check: dict | None, size: int) -> bool:
    """Whether ``check`` proves every byte of a ``size``-byte file in valid SHA-256 ranges."""
    if not check or check.get("method") != "sha256_ranges":
        return False
    ranges = proven_ranges(check, size)
    return len(ranges) == len(check.get("ranges") or []) and sum(r[1] for r in ranges) == size


def digest_proof(check: dict | None) -> bool:
    """Whether ``check`` is a well-formed whole-file digest proof."""
    md5 = (check or {}).get("md5")
    return isinstance(md5, str) and bool(_HEX32.fullmatch(md5)) and (check or {}).get("method") in _DIGEST_METHODS


def reusable_proof(check: dict, size: int) -> dict | None:
    """The part of a persisted check a later attempt may build on: a well-formed digest proof, or its valid
    range prefix (possibly empty). A malformed digest is never reused."""
    if check.get("md5") or check.get("method") in _DIGEST_METHODS:
        return dict(check) if digest_proof(check) else None
    if "ranges" in check:
        # Range proof only under its own method: ranges recorded under any other (or none) prove nothing and
        # are proved again from the start.
        ranges = proven_ranges(check, size) if check.get("method") == "sha256_ranges" else []
        return {**check, "ranges": ranges, "method": "sha256_ranges"}
    return None


def _range_mode(source: SourceFile, identity, check: dict | None) -> bool:
    if check is not None and "ranges" in check:
        return True
    return not identity.native_md5 and source.size > RANGE_BYTES


def _saved(source: SourceFile, identity, check: dict) -> SavedFile:
    method = check.get("method") or "sha256_ranges"
    return SavedFile(
        source.path, identity.uri, source.size, identity.version, check.get("md5") or "", method, source.ident
    )


async def _prove_ranges(
    source, identity, check, *, address, keys, storage, root, python, progress, checks
) -> dict | None:
    """Prove ``source`` against its stored copy range by range (SHA-256 on both sides), from the first range
    not yet proved for this same pair. None when a range differs; TimeoutError at the deadline."""
    ranges = proven_ranges(check, source.size)  # only well-formed, contiguous proof of this size carries on
    expected_next = sum(r[1] for r in ranges)
    try:
        step = int(check.get("range_bytes") or RANGE_BYTES)
        if step <= 0:
            step = RANGE_BYTES
    except (TypeError, ValueError):
        step = RANGE_BYTES
    check = {
        "ident": source.ident,
        "size": source.size,
        "uri": identity.uri,
        "version": identity.version,
        "ranges": ranges,
        "method": "sha256_ranges",
        "range_bytes": step,
    }
    offset = expected_next
    while offset < source.size:
        length = min(step, source.size - offset)
        try:
            status, out = await run_node_command(
                address,
                command=range_digest_command(source.path, source.ident, offset, length, root, python),
                timeout=_bounded(COMMAND_TIMEOUT),
                **keys,
            )
        except NodeSyncError:
            # This range did not finish in one command: later ranges are half the size (never below
            # MIN_RANGE_BYTES), recorded before the attempt ends, so a slow node still makes progress.
            check["range_bytes"] = max(MIN_RANGE_BYTES, step // 2)
            checks[source.path] = check
            await progress.save(checks, force=True)
            raise TimeoutError("range digest did not finish") from None
        if status != 0:
            return None
        try:
            stored = await asyncio.wait_for(
                storage.range_sha256(identity, offset, length), timeout=_bounded(STORAGE_TIMEOUT)
            )
        except TimeoutError:
            from app.services import work_node_records as records

            if not records.expired():
                # The stored side's read did not finish (not the attempt's deadline): smaller ranges next time.
                check["range_bytes"] = max(MIN_RANGE_BYTES, step // 2)
                checks[source.path] = check
                await progress.save(checks, force=True)
            raise
        if out.decode().strip() != stored:
            return None
        check["ranges"].append([offset, length, stored])
        checks[source.path] = check
        offset += length
        await progress.save(checks)
        await progress.tick()
    return check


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
    # The attempt's deadline (or the save's, before deletion was authorized) passed: why the VM is kept is decided on
    # the freshly locked row (``decided_on_row``).
    expired: bool = False


@dataclass
class StopClaim:
    """The claim a Stop holds (its ``stop_claimed_at``), renewed on progress, and the attempt's deadlines."""

    session_factory: object
    node_id: int
    org_id: int
    held: datetime
    started_at: datetime = field(default_factory=_now)
    # True when this Stop took over an interrupted one: an earlier command may still be writing.
    takeover: bool = False
    # Set once known: the attempt this claim recorded, and the VM it is releasing.
    attempt_id: str | None = None
    vm: str | None = None
    # The complete binding (``work_node_records.binding_doc``) this Stop acts on: every write, including the
    # one before deletion and the release proof, changes nothing once the row's binding changed.
    binding: dict | None = None

    def guard(self) -> dict:
        """The full claim guard every Stop write and the final record use: this claim, still fresh, inside its
        attempt's time, for its attempt and bound VM."""
        from app.services.work_node_service import STOP_CLAIM_TTL

        now = _now()
        return {
            "held": self.held,
            "now": now,
            "fresh_after": now - STOP_CLAIM_TTL,
            "deadline": self.started_at + ATTEMPT_BUDGET,
            "attempt_id": self.attempt_id,
            "vm": self.vm,
            "binding": self.binding,
        }

    async def renew(self) -> bool:
        from app.services import work_node_records as records

        guard = self.guard()
        new = await records.renew_stop_claim(self.session_factory, node_id=self.node_id, org_id=self.org_id, **guard)
        if new is None:
            return False
        self.held = guard["now"]
        return True

    async def store_part(self, key: str, value, *, merge: bool = False) -> None:
        """Store one part of the Stop state (``merge``: add these entries), never rewriting the rest."""
        from app.services import work_node_records as records

        if not await records.write_stop_part(
            self.session_factory,
            node_id=self.node_id,
            org_id=self.org_id,
            key=key,
            value=value,
            merge=merge,
            **self.guard(),
        ):
            raise ClaimLost()

    async def append_ranges(
        self, file_path: str, ranges: list, *, replace: bool = False, identity: dict | None = None
    ) -> None:
        """One page of new range proofs for ``file_path``, tagged with the attempt that produced them and the
        identity they prove (the source version and the stored copy): see ``assembled_checks``."""
        from app.services import work_node_records as records

        page = {"attempt": self.attempt_id, **(identity or {}), "ranges": ranges}
        if not await records.append_stop_ranges(
            self.session_factory,
            node_id=self.node_id,
            org_id=self.org_id,
            file_path=file_path,
            page=page,
            replace=replace,
            **self.guard(),
        ):
            raise ClaimLost()

    async def store(self, state: dict) -> None:
        from app.services import work_node_records as records

        if not await records.write_stop_state(
            self.session_factory, node_id=self.node_id, org_id=self.org_id, state=state, **self.guard()
        ):
            raise ClaimLost()


# A claim is renewed on progress at most this often.
RENEW_INTERVAL = timedelta(minutes=1)

# The most checks one checkpoint write carries (larger saves are written in several pages).
CHECKPOINT_PAGE = 200

# Time kept at the end of every attempt for recording its outcome under the claim.
FINAL_RECORD_RESERVE = timedelta(minutes=2)


def _termination_accepted_at(state: dict, vm: str | None) -> datetime | None:
    """When this VM's termination was accepted, from the Stop record (None if it was not, or not this VM)."""
    from app.platform.work_node_journal import parse_time

    if state.get("delete") not in ("accepted", "sent") or not vm or (state.get("save") or {}).get("vm") != vm:
        return None
    # Each deletion is judged by its own record: an accepted one by its acceptance, a sent one without a
    # recorded answer by its own send (never an earlier deletion's acceptance). A missing or unreadable time
    # never makes an outstanding deletion settled: it stays outstanding.
    stamp = state.get("delete_accepted_at") if state.get("delete") == "accepted" else state.get("delete_sent_at")
    try:
        return parse_time(stamp) or datetime.min.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def _adopt(claim, binding: dict, observation) -> dict:
    """The one way a Stop keeps its binding current after its own observation (contact, deletion confirmation; the check
    immediately before deletion adopts nothing, so anything it newly recorded fails the deletion's guard): the journal that observation's guarded writes left (taking over an interrupted read, its
    evidence, its marker cleared) becomes the binding every later write and judgment of this Stop uses; anything
    another worker wrote still fails them."""
    from app.services.work_node_lifecycle import adopt_observed
    from app.services.work_node_records import binding_doc

    if getattr(observation, "evidence_journal", None) is None:
        return binding
    binding = adopt_observed(binding, observation)
    claim.binding = binding_doc(binding)
    return binding


async def _confirm_gone(adapter, binding: dict):
    """Poll after this VM's termination was accepted, until the provider proves it gone (``proves_released``). Each
    poll observes on the journal the previous poll's own guarded read left (``adopt_observed``), inconclusive ones
    included: a poll that took over an interrupted read and kept its marker hands that marker to the next poll, never
    the binding it started from. The observation the polls ended on (proving or not; the caller adopts it, ``_adopt``,
    and judges it, ``_record_release``), carrying the journal they left, or None when no poll answered."""
    import asyncio

    from app.platform.work_node_inventory import proves_released
    from app.services.work_node_lifecycle import adopt_observed, observe_bound

    last = None
    try:
        for _ in range(DELETE_POLLS):
            # Confirming this Stop's own deletion: another VM it reports is kept as evidence; the expected deletion of
            # its own target is not new evidence.
            observation = await _call(60, observe_bound(adapter, binding, own_deletion=True))
            binding = adopt_observed(binding, observation)
            last = replace(observation, evidence_journal=binding.get("raw_journal"))
            if proves_released(observation):
                return last
            await asyncio.sleep(_bounded(DELETE_POLL_INTERVAL))
    except TimeoutError:
        pass  # the attempt's time ran out: the deletion stays outstanding for the next attempt
    return last


async def _record_release(claim, binding: dict, observation, *, evidence_gap: str | None = None) -> bool:
    """Record the one release proof (``release_proof``) for an observation, with any obligation it leaves
    in the same write; False when it proves nothing."""
    from app.platform.work_node_inventory import release_proof

    proof = release_proof(binding, observation, at=_now().isoformat(), evidence_gap=evidence_gap)
    if proof is None:
        return False
    await claim.store_part("gone", proof)
    return True


def recorded_release(node, *, prefix: str) -> "StopResult | None":
    """The finished release a valid recorded proof stands for (``released_record``): the committed save's
    files and any recorded evidence gap, or None. Every Stop path, before any counting or provider call."""
    from app.platform.work_node_inventory import released_record

    if released_record(node) is None:
        return None
    state = dict((node.provider_metadata or {}).get("stop") or {})
    save = state.get("save") or {}
    committed = save if save.get("vm") and save.get("vm") == node.provider_instance_id else None
    return StopResult(
        None,
        files=_files(committed) if committed else (),
        prefix=prefix,
        evidence_gap=None
        if committed
        else ((state.get("gone") or {}).get("evidence_gap") or state.get("evidence_gap")),
    )


async def release(node, *, adapter, storage, working_bucket: str, claim: StopClaim) -> StopResult:
    """Save then delete the node's bound VM and confirm it is gone (see module docstring), every remote
    wait bounded by the attempt's remaining time."""
    # The release ends FINAL_RECORD_RESERVE before the attempt does, so its outcome is always recorded under
    # a live claim (an attempt never runs out of time between its effects and their record).
    from app.services import work_node_records as records

    ends = claim.started_at + ATTEMPT_BUDGET - FINAL_RECORD_RESERVE
    try:
        with records.within((ends - _now()).total_seconds()):
            return await _release(node, adapter=adapter, storage=storage, working_bucket=working_bucket, claim=claim)
    except TimeoutError:
        logger.warning("Work node %s: the Stop attempt ran out of time; kept for the next attempt", node.id)
        return StopResult(STOP_SAVE_FAILED, expired=True)


def decided_on_row(node, outcome: StopResult, *, prefix: str) -> StopResult:
    """The one final decision of a Stop, made on its freshly locked row: a valid recorded release proof
    (``recorded_release``, the one validator, against the row's binding now) is a finished release whatever this
    worker's own result said (a proof whose acknowledgment was lost); a missing or mismatched one never is. An attempt
    whose deadline passed authorizes nothing more and keeps the VM; why is the committed Stop state's: a deletion that
    may have been sent (``sent`` or ``accepted``) stays unconfirmed, reconciled before any later effect; a VM the
    persisted evidence authorizes had no save established it may delete on; anything else is unknown. Otherwise the
    worker's result."""
    if outcome.stop_failure:
        released = recorded_release(node, prefix=outcome.prefix or prefix)
        if released is not None:
            return released
    if outcome.expired:
        from app.platform.work_node_evidence import persisted_authorizes
        from app.platform.work_node_inventory import binding_of

        state = (node.provider_metadata or {}).get("stop") or {}
        if state.get("delete") in ("sent", "accepted"):
            return StopResult(STOP_DELETE_UNCONFIRMED, prefix=outcome.prefix)
        # A save is only ever attempted on a VM the persisted evidence authorizes (the same rules live Stop applies,
        # ``persisted_authorizes``); anything else (an unresolved launch, an unverified or contested identity, an
        # open read, recorded deletion) is not known.
        saved_on = persisted_authorizes(binding_of(node))
        return StopResult(STOP_SAVE_FAILED if saved_on else STOP_STATE_UNKNOWN, prefix=outcome.prefix)
    return outcome


async def _release(node, *, adapter, storage, working_bucket: str, claim: StopClaim) -> StopResult:
    from app.platform.work_node_inventory import binding_of

    state = dict((node.provider_metadata or {}).get("stop") or {})
    prefix = storage.build_uri(working_bucket, f"sessions/{node.id}/outputs/") if working_bucket else ""
    binding = binding_of(node)
    if adapter.is_local != bool(binding.get("simulated")):
        # Bound by another backend than the active one (a real VM under local mode, or a simulated node under a
        # real backend): nothing about it is observed, released or recorded here.
        logger.warning("Work node %s was bound by another Work Node backend than the active one", node.id)
        return StopResult(STOP_STATE_UNKNOWN, prefix=prefix)
    done = recorded_release(node, prefix=prefix)
    if done is not None:
        # A valid proof this exact VM is gone was already recorded: nothing more is asked of the provider.
        return done
    if adapter.is_local:
        # A simulated node has no VM and nothing to save; it still records the same release proof every
        # release does, so key replacement and every other reader of that proof behave as for a real one.
        from app.platform.work_node_inventory import simulated_release_proof

        proof = simulated_release_proof(binding, at=_now().isoformat())
        if proof is None:
            return StopResult(STOP_STATE_UNKNOWN, prefix=prefix)
        await claim.store_part("gone", proof)
        return StopResult(None, prefix=prefix)
    from app.services.work_node_contact import contact

    from app.platform.work_node_inventory import proves_released

    vm = node.provider_instance_id or node.gce_instance_name
    committed = state.get("save") if (state.get("save") or {}).get("vm") == node.provider_instance_id else None
    accepted_at = _termination_accepted_at(state, vm)
    if accepted_at is not None:
        # This VM's deletion may have been accepted and is still outstanding: reconciled before any effect.
        gone = await _confirm_gone(adapter, binding)
        binding = _adopt(claim, binding, gone)
        if gone is not None and await _record_release(claim, binding, gone):
            return StopResult(None, files=_files(committed) if committed else (), prefix=prefix)
    # Every observation below passes the one release judgment: identity first, then proof of absence.
    seen = await _call(120, contact(adapter, binding))
    observation = seen.observation
    binding = _adopt(claim, binding, observation)
    # (``contact`` observed through the one observation owner: anything new it saw is already persisted.)
    if observation.state == "unknown" or (observation.state not in ("absent",) and not observation.identity_matches):
        return StopResult(STOP_STATE_UNKNOWN, prefix=prefix)
    from app.platform.work_node_evidence import observation_authorizes

    if (
        accepted_at is None
        and observation.state not in ("absent", "terminated")
        and not observation_authorizes(binding, observation)
    ):
        # A visible VM with deletion evidence (deleted, deleting, unreadable) that is not this Stop's own outstanding
        # deletion (handled below, never repeated): nothing is saved from it or deleted; the keys are kept.
        logger.warning("Work node %s: its VM shows deletion evidence; nothing is done to it", node.id)
        return StopResult(STOP_STATE_UNKNOWN, prefix=prefix)
    if observation.state == "absent" and not proves_released(observation):
        # Not proven gone (EC2 can answer NotFound for an instance it does not show yet): never released on it.
        logger.warning("Work node %s: its VM is not listed, and nothing proves it terminated", node.id)
        return StopResult(STOP_DELETE_UNCONFIRMED if accepted_at else STOP_STATE_UNKNOWN, prefix=prefix)
    if accepted_at is not None and not proves_released(observation):
        # Still verifiably there after a deletion that may have been accepted. Nothing is saved or deleted
        # again until the provider's own record of that deletion settles it as refused: elapsed time is never
        # evidence that it lapsed (addendum rule 4). Accepted or unknown, it stays outstanding.
        settled = await _call(120, adapter.settle_deletion(binding, operation=state.get("delete_operation")))
        if settled != "refused" or observation.state != "running":
            return StopResult(STOP_DELETE_UNCONFIRMED, prefix=prefix)
        logger.warning("Work node %s: its deletion was refused (the VM is still running)", node.id)
        state = {**state, "delete": "refused", "delete_refused_at": _now().isoformat()}
        await claim.store(state)
    if observation.state in ("absent", "terminated"):
        gap = None if committed else "vm_removed_before_save"
        # The proof and what it leaves owed are one write: a restart can never find one without the other.
        if not await _record_release(claim, binding, observation, evidence_gap=gap):
            return StopResult(STOP_STATE_UNKNOWN, prefix=prefix)
        if committed:
            return StopResult(None, files=_files(committed), prefix=prefix)
        # Removed outside bioAF before a proven save: nothing is invented and nothing waits for it.
        logger.warning("Work node %s was removed before its outputs were proven saved", node.id)
        return StopResult(None, prefix=prefix, evidence_gap=gap)
    if observation.state == "stopping":
        return StopResult(STOP_DELETE_UNCONFIRMED, prefix=prefix)
    if observation.state != "running":
        return StopResult(STOP_STATE_UNKNOWN, prefix=prefix)
    # The VM is running: the scientist may have kept working, so any earlier save is saved again.
    address = seen.address
    if not (working_bucket and address and node.sync_private_key and node.host_public_key):
        return StopResult(STOP_SAVE_FAILED, prefix=prefix)

    checkpoint = checkpoint_writer(claim, state)

    progress = Progress(renew=claim.renew, save_deadline=claim.started_at + SAVE_BUDGET, checkpoint=checkpoint)

    async def store_operations(log: list) -> None:
        state["operations"] = log
        await claim.store_part("operations", log)  # only the operation log, never the checks

    operations = Operations(
        store=store_operations,
        storage=storage,
        working_bucket=working_bucket,
        session_id=node.id,
        usual_prefix=prefix,
        log=list(state.get("operations") or []),
        # A prior send is possible after any recorded operation, an earlier failed Stop or a resumed attempt.
        usual_allowed=not state.get("operations")
        and not (node.stop_attempts or 0)
        and not (state.get("attempt") or {}).get("resumed")
        and not getattr(claim, "takeover", False),
    )
    from app.services import work_node_records as records

    # The save's deadline holds through its commitment: a save not committed by then authorizes no deletion.
    with records.within((min(progress.save_deadline, claim.started_at + ATTEMPT_BUDGET) - _now()).total_seconds()):
        result = await save_with_recovery(
            adapter=adapter,
            address=address,
            sync_private_key=node.sync_private_key,
            host_public_key=node.host_public_key,
            storage=storage,
            operations=operations,
            previous=assembled_checks(state),
            progress=progress,
        )
        # A save proven only after its cutoff is not timely: it authorizes no deletion this attempt.
        late = result.ok and records.expired()
        if result.ok and not late:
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
            if records.expired():
                # Its commitment came back after the cutoff: not confirmed timely, so no deletion this attempt (the
                # next one saves again from the progress it keeps).
                return StopResult(STOP_SAVE_FAILED, prefix=prefix, expired=True)
    if late or not result.ok:
        logger.warning(
            "Work node %s: save not proven (%s); keeping the VM", node.id, result.detail or "past its cutoff"
        )
        if result.checks:
            await claim.store({**state, "checks": result.checks})  # progress kept for the next attempt
        return StopResult(STOP_SAVE_FAILED, prefix=prefix)
    if not await claim.renew():
        raise ClaimLost()
    again = await _call(120, contact(adapter, binding))
    if again.address != address:
        # Immediately before deletion: the same verified instance, still running, at the same address.
        return StopResult(STOP_STATE_UNKNOWN, prefix=prefix)
    # Immediately before deletion: the same files, unchanged, and the same stored versions. Anything written,
    # changed or removed since the inventory, or a stored copy replaced, keeps the VM for another save.
    changed = await revalidate_save(
        address=address,
        keys={"sync_private_key": node.sync_private_key, "host_public_key": node.host_public_key},
        storage=storage,
        files=result.files,
        present=result.present,
        progress=Progress(renew=claim.renew, save_deadline=datetime.max.replace(tzinfo=timezone.utc)),
    )
    if changed:
        logger.warning("Work node %s: %s since the save was proven; keeping the VM", node.id, changed)
        return StopResult(STOP_SAVE_FAILED, prefix=prefix)
    if not await claim.renew():
        raise ClaimLost()
    # Recorded before the request is sent: a reply that is lost leaves a deletion that may have happened, and
    # it is reconciled (never repeated, nothing saved again) before any later effect.
    # An earlier deletion's answer and operation never stand for this one.
    state = {k: v for k, v in state.items() if k not in ("delete_accepted_at", "delete_operation")}
    state = {**state, "delete": "sent", "delete_sent_at": _now().isoformat()}
    await claim.store(state)

    async def sent(operation: str) -> None:
        # The provider's own operation for this deletion, recorded the moment it exists: the only evidence
        # that can later settle it (``settle_deletion``).
        state["delete_operation"] = operation
        await claim.store_part("delete_operation", operation)

    try:
        from app.services.work_node_lifecycle import delete_bound
        from app.services.work_node_records import binding_doc as _binding_doc

        held_binding = getattr(claim, "binding", None)

        def adopt(current: dict | None) -> None:
            # While the deletion's own read is open, this Stop's writes are guarded by that read's marker too; after
            # it, by exactly the binding it held before.
            claim.binding = _binding_doc(current) if current is not None else held_binding

        accepted = await _call(
            120,
            delete_bound(
                adapter, binding, on_sent=sent, session_factory=getattr(claim, "session_factory", None), adopt=adopt
            ),
        )
    except TimeoutError:
        accepted = None  # unanswered: it may have been accepted
    if accepted is False:
        # Answered with a refusal: nothing was deleted, so the next attempt may save and delete again.
        await claim.store({**state, "delete": "refused"})
        return StopResult(STOP_DELETE_UNCONFIRMED, prefix=prefix)
    if accepted is None:
        return StopResult(STOP_DELETE_UNCONFIRMED, prefix=prefix)  # "sent": reconciled before any new effect
    state = {**state, "delete": "accepted", "delete_accepted_at": _now().isoformat()}
    await claim.store(state)  # accepted: until proven gone (or lapsed), nothing else is done to this VM
    gone = await _confirm_gone(adapter, binding)
    binding = _adopt(claim, binding, gone)
    if gone is None or not await _record_release(claim, binding, gone):
        return StopResult(STOP_DELETE_UNCONFIRMED, prefix=prefix)
    return StopResult(None, files=result.files, prefix=prefix)


# What a range proof proves: this version of the source file against this stored copy.
_RANGE_IDENTITY = ("ident", "size", "uri", "version")


def range_identity(check: dict) -> dict:
    return {k: check.get(k) for k in _RANGE_IDENTITY}


def assembled_checks(state: dict) -> dict:
    """The checks a Stop recorded, each file's range proofs rebuilt by one rule across attempts and restarts:
    the inline ranges of its check and every page proving the check's own identity (``_RANGE_IDENTITY``),
    merged by offset. Ranges that agree are one proof; two different digests for one range discard the
    merge from there (it is proved again); ``proven_ranges`` keeps the valid contiguous prefix."""
    import copy

    checks = copy.deepcopy(dict(state.get("checks") or {}))
    for path, pages in (state.get("ranges") or {}).items():
        check = checks.get(path)
        if check is None or not isinstance(pages, list) or check.get("md5"):
            continue
        own = range_identity(check)
        candidates = [list(r) for r in check.get("ranges") or [] if isinstance(r, (list, tuple))]
        for page in pages:
            if isinstance(page, dict) and {k: page.get(k) for k in _RANGE_IDENTITY} == own:
                candidates.extend(list(r) for r in page.get("ranges") or [] if isinstance(r, (list, tuple)))
        by_offset: dict = {}
        conflict_at = None
        for r in candidates:
            if len(r) != 3:
                continue
            known = by_offset.get(r[0])
            if known is not None and known != r:
                conflict_at = r[0] if conflict_at is None else min(conflict_at, r[0])
            by_offset.setdefault(r[0], r)
        merged = [by_offset[k] for k in sorted(by_offset, key=lambda v: (not isinstance(v, int), v))]
        if conflict_at is not None:
            merged = [r for r in merged if isinstance(r[0], int) and r[0] < conflict_at]
        size = check.get("size") if isinstance(check.get("size"), int) else 0
        check["ranges"] = proven_ranges({"ranges": merged}, size)
    return checks


def checkpoint_writer(claim, state: dict):
    """The checkpoint a save calls with its checks. Independent snapshots are compared with what was stored
    (a growing check is never compared with itself). A file's range proofs are appended as pages of only the
    new ranges (each tagged with its producing attempt); the rest of a check is written only when it changes,
    in pages of ``CHECKPOINT_PAGE`` files. ``state`` follows, so a later full write never drops them."""
    import copy

    stored_checks = assembled_checks(state)

    def without_ranges(check: dict) -> dict:
        return {k: v for k, v in check.items() if k != "ranges"}

    async def checkpoint(checks: dict) -> None:
        meta: dict = {}
        for path, check in checks.items():
            before = stored_checks.get(path)
            ranges = list(check.get("ranges") or []) if "ranges" in check else None
            if ranges is not None:
                same = before is not None and range_identity(before) == range_identity(check)
                known = list((before or {}).get("ranges") or []) if same else []
                extends = same and known == ranges[: len(known)]
                new = ranges[len(known) :] if extends else ranges
                if new or not extends:
                    await claim.append_ranges(
                        path, copy.deepcopy(new), replace=not extends, identity=range_identity(check)
                    )
            if before is None or without_ranges(before) != without_ranges(check):
                meta[path] = {**copy.deepcopy(without_ranges(check)), **({"ranges": []} if ranges is not None else {})}
            stored_checks[path] = copy.deepcopy(check)
        items = list(meta.items())
        for start in range(0, len(items), CHECKPOINT_PAGE):
            await claim.store_part("checks", dict(items[start : start + CHECKPOINT_PAGE]), merge=True)
        state["checks"] = copy.deepcopy(stored_checks)

    return checkpoint


def _files(save: dict) -> tuple[SavedFile, ...]:
    return tuple(SavedFile(**f) for f in save.get("files") or [])


# -- One attempt --------------------------------------------------------------------------------------


def begin_attempt(node, claim: StopClaim) -> dict:
    """The attempt this Stop runs, as its claim recorded it in the claim's own write
    (``work_node_service.plan_attempt``): resumed with its original start, so its deadlines hold, or new with fresh
    time. Adopted here; never written separately."""
    from app.platform.work_node_journal import parse_time

    attempt = dict((((node.provider_metadata or {}).get("stop") or {}).get("attempt")) or {})
    claim.started_at = parse_time(attempt.get("started_at")) or _now()
    claim.attempt_id = attempt.get("id")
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


# -- Recovering a disconnected copy ------------------------------------------------------------------


def _operation_id() -> str:
    import uuid

    return uuid.uuid4().hex


@dataclass
class Operations:
    """The save's copy operations and their destinations, recorded under the claim before each send.

    The first directory sync of a node's first save uses the usual ``sessions/<id>/outputs/`` prefix. Once
    a prior send is possible (any recorded operation, or an earlier or interrupted Stop), every new command
    gets a fresh ``work-node-saves/<session>/<operation>/`` prefix no other writer can have used.
    """

    store: object  # async callable(list[dict]) persisting the operation log
    storage: object
    working_bucket: str
    session_id: int
    usual_prefix: str
    log: list = field(default_factory=list)
    usual_allowed: bool = True

    def _fresh_prefix(self, op_id: str) -> str:
        return self.storage.build_uri(self.working_bucket, f"work-node-saves/{self.session_id}/{op_id}/")

    async def reserve(self, kind: str, path: str | None = None) -> dict:
        op_id = _operation_id()
        use_usual = kind == "dir" and self.usual_allowed and not self.log
        op = {
            "id": op_id,
            "kind": kind,
            "prefix": self.usual_prefix if use_usual else self._fresh_prefix(op_id),
            "state": "reserved",
            "at": _now().isoformat(),
        }
        if path is not None:
            op["path"] = path
        self.log.append(op)
        await self.store(self.log)  # type: ignore[operator]
        return op

    async def mark(self, op: dict, state: str, **fields) -> None:
        op.update(state=state, **fields)
        await self.store(self.log)  # type: ignore[operator]


async def _run_wrapped(
    address: str, keys: dict, op: dict, copy: str, *, python: str, operations: Operations | None = None
) -> str:
    """Run ``copy`` under the wrapper; ``"ok"``, ``"failed"``, ``"timeout"`` or ``"unresolved"``.

    The wrapper's start acknowledgement is recorded on the operation as soon as it arrives (not when the
    command ends). A full timeout observed after it is recorded before the record is probed, and a probe
    that cannot read the record never erases it.
    """
    import time

    from app.services import work_node_copy

    command = work_node_copy.wrapped_command(
        copy,
        operation_id=op["id"],
        timeout=work_node_copy.COPY_TIMEOUT,
        grace=work_node_copy.TERMINATE_GRACE,
        record_dir=work_node_copy.RECORD_DIR,
        python=python,
    )
    started: list[float] = []

    async def on_started() -> None:
        started.append(time.monotonic())
        if operations is not None:
            await operations.mark(op, "started", started_at=_now().isoformat())

    try:
        status, out = await run_node_command(
            address,
            command=command,
            timeout=_bounded(work_node_copy.COPY_TIMEOUT + 30),
            on_started=on_started,
            **keys,
        )
    except NodeSyncError:
        observed = bool(started) and time.monotonic() - started[0] >= work_node_copy.COPY_TIMEOUT
        if observed and operations is not None:
            await operations.mark(op, "started", timeout_observed=True)
        probed = await _probe(address, keys, op, python=python)
        if probed == "unresolved" and (observed or op.get("timeout_observed")):
            return "timeout"
        return probed
    if status == 0:
        return "ok"
    if status == work_node_copy.EXIT_TIMEOUT and out.startswith(b"started\n") and b"\ntimeout\n" in out:
        return "timeout"  # the watchdog's own timeout, reported explicitly
    if status == work_node_copy.EXIT_UNRESOLVED:
        return "unresolved"
    return "failed"


async def _probe(address: str, keys: dict, op: dict, *, python: str) -> str:
    """After a lost reply: read the operation's record once (10 seconds). Missing status never erases an
    observed timeout; only a record of this operation on this boot is used."""
    from app.services import work_node_copy

    try:
        status, out = await run_node_command(
            address,
            command=work_node_copy.probe_command(op["id"], record_dir=work_node_copy.RECORD_DIR, python=python),
            timeout=_bounded(10),
            **keys,
        )
    except (NodeSyncError, TimeoutError):
        return "unresolved"
    if status != 0:
        return "unresolved"
    record = work_node_copy.parse_probe(out, operation_id=op["id"], expected_boot=None)
    if record.state == "timeout":
        return "timeout"
    if record.state == "exited":
        return "ok" if record.exit == 0 else "failed"
    return "unresolved"


def _relay_operation(operations: Operations, source: SourceFile) -> dict | None:
    """An unfinished relay of exactly this source file (same path and identity), to resume."""
    for op in reversed(operations.log):
        if op.get("kind") == "relay" and op.get("path") == source.path:
            # The latest relay of this path decides: a retired one (its writer ended) is never resumed.
            if op.get("state") in ("relayed", "retired"):
                return None
            return op if op.get("ident") == source.ident else None
    return None


# Copy operation states that end nothing: an operation found in one of them at the start of a save was
# interrupted (a restart between its outcome and its retirement, or before any outcome).
_UNSETTLED_COPY_STATES = ("reserved", "started", "timeout", "unresolved", "failed")


def _latest_op(operations: Operations, kind: str, source: SourceFile) -> dict | None:
    """The latest ``kind`` operation of this file's path (any source version), or None."""
    for op in reversed(operations.log):
        if op.get("kind") == kind and op.get("path") == source.path:
            return op
    return None


def _relayed_delivery(operations: Operations, source: SourceFile) -> tuple[str, dict] | None:
    """The object a finished relay of exactly this source delivered, and that relay; None once disproved."""
    op = _latest_op(operations, "relay", source)
    if op and op.get("state") == "relayed" and op.get("ident") == source.ident and not op.get("disproved"):
        return str(op["prefix"]) + source.path, op
    return None


def _finished_copy(operations: Operations, source: SourceFile) -> tuple[str, dict] | None:
    """The object an earlier direct copy of exactly this source delivered and finished ("ok"), and that copy:
    a successor proves it rather than copying the file again. None once a final check disproved it."""
    op = _latest_op(operations, "file", source)
    if op and op.get("state") == "ok" and op.get("ident") == source.ident and not op.get("disproved"):
        return str(op["prefix"]) + source.path, op
    return None


async def _timed_out_delivery(storage, operations: Operations, source: SourceFile) -> tuple[str, dict] | None:
    """A protected copy of the object a direct copy of exactly this source delivered before running to its
    timeout (the wrapper ended it, but it cannot be proven gone), and that timed-out copy; None when no whole
    object of its size is there, its version is not immutable, or a final check disproved it."""
    for op in reversed(operations.log):
        if (
            op.get("kind") == "file"
            and op.get("path") == source.path
            and op.get("ident") == source.ident
            and op.get("state") == "retired"
            and op.get("cause") == "timeout"
        ):
            if op.get("disproved"):
                return None
            uri = str(op["prefix"]) + source.path
            if not await _delivered(storage, uri, source):
                return None
            # Only a protected copy of the exact immutable version read now is ever trusted, never the object in
            # place.
            isolated = await _protected_copy(storage, operations, uri, relative=source.path, origin=op)
            return (isolated, op) if isolated is not None else None
    return None


async def _reusable_delivery(storage, operations: Operations, source: SourceFile) -> tuple[str, dict] | None:
    """The one decision about what an earlier copy of exactly this source delivered, made the same way by
    the attempt that ran the copy and by every successor: where to prove it, and the operation it came from
    (marked disproved if the final check cannot prove it, so it is never reused again)."""
    return (
        _relayed_delivery(operations, source)
        or _finished_copy(operations, source)
        or await _timed_out_delivery(storage, operations, source)
    )


async def _protected_copy(
    storage, operations: Operations, uri: str, *, relative: str | None = None, origin: dict | None = None
) -> str | None:
    """A create-only copy of the object at ``uri``, pinned to the version read now, into a fresh operation's
    own prefix (at ``relative`` beneath it); None when that version is not immutable (it could still change)
    or the copy fails. The isolate operation records the operation it protects (``origin``)."""
    from app.adapters.models import immutable_version

    try:
        identity = await asyncio.wait_for(storage.object_identity(uri), timeout=_bounded(STORAGE_TIMEOUT))
        if not immutable_version(identity.version):
            return None
        isolated = await operations.reserve("isolate")
        if origin is not None:
            await operations.mark(isolated, "reserved", origin=origin.get("id"))
        relative = relative or uri.rsplit("/", 1)[-1]
        made = await asyncio.wait_for(
            storage.copy_create_only(uri, isolated["prefix"] + relative, source_identity=identity),
            timeout=_bounded(STORAGE_TIMEOUT),
        )
        return made.uri
    except TimeoutError:
        raise
    except Exception as exc:
        logger.warning("A retired copy's object could not be isolated: %s", type(exc).__name__)
        return None


def _relay_eligible(operations: Operations, source: SourceFile) -> bool:
    """Whether this exact source's own direct copy ran to its full timeout (it is relayed from then on)."""
    return any(
        op.get("kind") == "file"
        and op.get("path") == source.path
        and op.get("state") == "retired"
        and op.get("cause") == "timeout"
        and (op.get("ident") == source.ident or (op.get("relay") or {}).get("ident") == source.ident)
        for op in operations.log
    )


async def _settle_operations(operations: Operations) -> None:
    """The one durable decision about earlier copies, made before anything new is sent: every directory or
    file copy left unsettled by an interruption is retired, with the cause its record proves (a recorded
    or observed full timeout stays a timeout, so the save method it settles is kept)."""
    changed = False
    for op in operations.log:
        if op.get("kind") not in ("dir", "file") or op.get("state") not in _UNSETTLED_COPY_STATES:
            continue
        timed_out = op.get("state") == "timeout" or op.get("timeout_observed")
        op.update(state="retired", cause="timeout" if timed_out else op.get("state"))
        changed = True
    if changed:
        await operations.store(operations.log)  # type: ignore[operator]


async def save_with_recovery(**kwargs) -> SaveResult:
    """``_save_with_recovery`` admitted as one background storage write: a storage pause refuses it before
    anything is reserved or sent (the VM is kept), and a destroy that pauses writes waits for it."""
    from app.services.storage_write_admission import StorageWritesPaused, background_write

    try:
        async with background_write("work-node-save"):
            return await _save_with_recovery(**kwargs)
    except StorageWritesPaused:
        return SaveResult(
            False, STOP_SAVE_FAILED, detail="storage writes are paused", checks=dict(kwargs.get("previous") or {})
        )


async def _save_with_recovery(
    *,
    adapter,
    address: str,
    sync_private_key: str,
    host_public_key: str,
    storage,
    operations: Operations,
    previous: dict | None = None,
    progress: Progress | None = None,
    root: str | None = None,
    python: str | None = None,
) -> SaveResult:
    """Save ``root`` with every copy under the wrapper, recovering from a copy that outlives its connection.

    A directory sync that finishes is verified as usual. One that reached its full timeout switches this
    save to one regular file per copy command, each on a fresh prefix, after the interrupted destination is
    retired (only durable versions already there are verified in place). A lost reply with no proven
    timeout retires its destination and the next attempt starts on a fresh prefix. A file whose own copy
    timed out is marked for relay through the backend.
    """
    root = root or OUTPUTS
    python = python or NODE_PYTHON
    progress = progress or Progress()
    keys = {"sync_private_key": sync_private_key, "host_public_key": host_public_key}
    previous = previous or {}
    await _settle_operations(operations)
    if _directory_sync_timed_out(operations.log):
        # A directory sync that ran to its full timeout settles the method for this save, across attempts:
        # one file per copy, keeping every copy an earlier attempt already verified.
        return await _save_file_by_file(
            adapter=adapter,
            address=address,
            keys=keys,
            storage=storage,
            operations=operations,
            retired=None,
            previous=previous,
            progress=progress,
            root=root,
            python=python,
        )
    finished = _finished_directory_copy(operations.log, previous)
    if finished is not None:
        # An earlier attempt's transfer finished and its verification was cut off: the copies stay where they
        # are and their checks carry on; only files changed or added since are copied (one per command).
        return await _save_file_by_file(
            adapter=adapter,
            address=address,
            keys=keys,
            storage=storage,
            operations=operations,
            retired=finished,
            previous=previous,
            progress=progress,
            root=root,
            python=python,
        )
    if not _copy_fits():
        return SaveResult(False, STOP_SAVE_FAILED, detail="not enough time left for a copy", checks=previous)
    op = await operations.reserve("dir")
    copy = sync_outputs_command(adapter.output_sync_command(op["prefix"]), outputs=root)
    outcome = await _run_wrapped(address, keys, op, copy, python=python, operations=operations)
    await operations.mark(op, outcome)
    if outcome == "ok":
        return await save_and_verify(
            sync_command=None,
            address=address,
            sync_private_key=sync_private_key,
            host_public_key=host_public_key,
            storage=storage,
            prefix_uri=op["prefix"],
            previous=previous,
            progress=progress,
            root=root,
            python=python,
        )
    if outcome == "failed":
        return SaveResult(False, STOP_SAVE_FAILED, detail="the sync failed", checks=previous)
    # The destination may still receive writes from the interrupted command: retired before any replacement.
    await operations.mark(op, "retired", cause=outcome)
    if outcome == "unresolved":
        return SaveResult(
            False,
            STOP_SAVE_FAILED,
            detail="the sync's outcome is unknown; retried on a fresh prefix",
            checks=previous,
        )
    return await _save_file_by_file(
        adapter=adapter,
        address=address,
        keys=keys,
        storage=storage,
        operations=operations,
        retired=op,
        previous=previous,
        progress=progress,
        root=root,
        python=python,
    )


def _finished_directory_copy(log: list, previous: dict) -> dict | None:
    """The latest directory transfer that finished (its command exited 0, so nothing still writes to it)
    while checks of copies under it are still owed: an attempt's verification was cut off, and a new
    transfer would discard them. None when there is nothing to resume there."""
    for op in reversed(log):
        if op.get("kind") != "dir":
            continue
        if op.get("state") != "ok":
            return None
        prefix = op.get("prefix") or ""
        return op if any(str(c.get("uri") or "").startswith(prefix) for c in previous.values()) else None
    return None


async def _delivered(storage, uri: str, source: SourceFile) -> bool:
    """Whether a whole object of ``source``'s size is at ``uri`` (proved byte for byte afterwards)."""
    from app.adapters.models import StorageObjectNotFound

    try:
        identity = await asyncio.wait_for(storage.object_identity(uri), timeout=_bounded(STORAGE_TIMEOUT))
        return identity.size_bytes == source.size
    except StorageObjectNotFound:
        return False


def _directory_sync_timed_out(log: list) -> bool:
    return any(o.get("kind") == "dir" and o.get("state") == "retired" and o.get("cause") == "timeout" for o in log)


def _carried(previous: dict) -> dict[str, str]:
    """Where an earlier attempt's checked copies are (path -> URI): reused when still the same bytes."""
    return {path: check["uri"] for path, check in previous.items() if check.get("uri")}


def _complete(check: dict | None, size: int) -> bool:
    return digest_proof(check) or range_proof_complete(check, size)


async def _save_file_by_file(*, adapter, address, keys, storage, operations, retired, previous, progress, root, python):
    from app.adapters.models import immutable_version

    status, out = await run_node_command(
        address, command=inventory_command(root, python), timeout=_bounded(COMMAND_TIMEOUT), **keys
    )
    if status != 0:
        return SaveResult(False, STOP_SAVE_FAILED, detail=f"inventory exited {status}", checks=previous)
    present, sources = parse_inventory(out)
    # Copies an earlier attempt checked (complete or in part) stay where they are; a copy that is no longer
    # the same bytes is not reused (its check no longer matches) and the file is copied again.
    locations: dict[str, str] = dict(_carried(previous))
    listed: set[str] = set()  # paths whose location is an object of the earlier directory transfer
    # Durable versions the interrupted sync already delivered are verified where they are.
    if retired is not None:
        # A finished transfer's objects are used where they are. A retired one's writer may still be running:
        # each object is first copied (create-only, from the exact version read) into this attempt's own fresh
        # prefix, and only that protected copy is ever proved or registered.
        protect = retired.get("state") == "retired"
        isolated = await operations.reserve("isolate") if protect else None
        try:
            for obj in await asyncio.wait_for(
                storage.list_objects(retired["prefix"]), timeout=_bounded(STORAGE_TIMEOUT)
            ):
                relative = obj.storage_uri[len(retired["prefix"]) :]
                if not relative or relative in locations or relative in (retired.get("disproved_paths") or ()):
                    continue  # a disproved object of the transfer is never used (or isolated) again
                identity = await asyncio.wait_for(
                    storage.object_identity(obj.storage_uri), timeout=_bounded(STORAGE_TIMEOUT)
                )
                if not immutable_version(identity.version):
                    continue
                listed.add(relative)
                if isolated is None:
                    locations[relative] = obj.storage_uri
                    continue
                copy = await asyncio.wait_for(
                    storage.copy_create_only(obj.storage_uri, isolated["prefix"] + relative, source_identity=identity),
                    timeout=_bounded(STORAGE_TIMEOUT),
                )
                locations[relative] = copy.uri
        except TimeoutError:
            raise  # the attempt's time: never swallowed as an unreadable listing
        except Exception:
            locations = dict(_carried(previous))
    # The operation each reused or new delivery came from: one the final check cannot prove is marked
    # disproved, and no later attempt reuses it (the file is sent again).
    origins: dict[str, dict] = {}
    prefix_uri = retired["prefix"] if retired is not None else operations.usual_prefix
    first = await save_and_verify(
        sync_command=None,
        address=address,
        sync_private_key=keys["sync_private_key"],
        host_public_key=keys["host_public_key"],
        storage=storage,
        prefix_uri=prefix_uri,
        previous=previous,
        progress=progress,
        root=root,
        python=python,
        locations=locations,
        partial=True,
    )
    if first.ok:
        return first
    unproved = sorted(p for p in listed if p not in first.checks)
    if retired is not None and unproved:
        # Objects of the earlier transfer that are not the file: recorded on it, never used again.
        known = list(retired.get("disproved_paths") or [])
        await operations.mark(retired, retired["state"], disproved_paths=sorted({*known, *unproved}))
    checks = {**previous, **first.checks}
    relay = []
    failed = 0
    for source in sources:
        if _complete(first.checks.get(source.path), source.size):
            continue
        check = first.checks.get(source.path)
        if check is not None and check.get("uri"):
            continue  # a range proof in progress on a stored copy: resumed by the final check
        delivery = await _reusable_delivery(storage, operations, source)
        if delivery is not None:
            # A finished relay or copy, or a protected copy of what a timed-out copy delivered: proved by the
            # final check, never copied again. Disproved once, it is set aside and the file is sent again.
            locations[source.path], origins[source.path] = delivery
            continue
        pending_relay = _relay_operation(operations, source)
        if pending_relay is None and _relay_eligible(operations, source):
            # This exact file's own copy already ran to its full timeout (recorded before any restart): it is
            # relayed, never sent as a direct copy again.
            pending_relay = await operations.reserve("relay", source.path)
            pending_relay["ident"] = source.ident
        if pending_relay is not None:
            uri = await relay_file(
                storage=storage,
                address=address,
                keys=keys,
                source=source,
                op=pending_relay,
                operations=operations,
                progress=progress,
                root=root,
                python=python,
            )
            if uri is None:
                relay.append(source.path)
            else:
                locations[source.path] = uri
                origins[source.path] = _latest_op(operations, "relay", source) or pending_relay
            continue
        if not _copy_fits():
            failed += 1  # no copy is started that cannot finish in this attempt: the next one makes it
            continue
        op = await operations.reserve("file", source.path)
        op["ident"] = source.ident  # the exact source this copy is of, for every later decision about it
        uri = op["prefix"] + source.path
        from app.platform.shell_args import shell_join

        # The file is read by the node program (opened beneath the root, its identity checked before and after),
        # never by a path the CLI resolves itself; a failed read fails the copy (pipefail).
        send = shell_join([python, "-I", "-c", _SEND_FILE, root, source.path, source.ident])
        copy = f"set -o pipefail; {send} | {storage.cli_upload_stdin(uri, source.size)}"
        outcome = await _run_wrapped(address, keys, op, copy, python=python, operations=operations)
        await operations.mark(op, outcome)
        if outcome == "ok":
            locations[source.path], origins[source.path] = uri, op
            # Progress: the claim is renewed after every finished copy (each copy is recorded "ok" with its
            # source identity, so a successor reuses it instead of copying it again).
            await progress.tick()
            continue
        await operations.mark(op, "retired", cause=outcome)
        locations.pop(source.path, None)
        if outcome == "timeout":
            # The same decision a successor makes: a whole object it published is proved only as a protected
            # copy of its exact version (its writer cannot be proven gone), and no relay is started for it.
            delivery = await _timed_out_delivery(storage, operations, source)
            if delivery is not None:
                locations[source.path], origins[source.path] = delivery
                continue
        if outcome == "timeout":
            # This file qualifies for relay: its own copy ran to the full timeout and was ended.
            await operations.mark(op, "retired", cause=outcome, relay={"path": source.path, "ident": source.ident})
            relay_op = _relay_operation(operations, source) or await operations.reserve("relay", source.path)
            relay_op.setdefault("ident", source.ident)
            uri = await relay_file(
                storage=storage,
                address=address,
                keys=keys,
                source=source,
                op=relay_op,
                operations=operations,
                progress=progress,
                root=root,
                python=python,
            )
            if uri is None:
                relay.append(source.path)
                continue
            locations[source.path] = uri
            origins[source.path] = _latest_op(operations, "relay", source) or relay_op
            continue
        failed += 1  # the other files are still copied and proved, so a later attempt keeps them
    final = await save_and_verify(
        sync_command=None,
        address=address,
        sync_private_key=keys["sync_private_key"],
        host_public_key=keys["host_public_key"],
        storage=storage,
        prefix_uri=prefix_uri,
        previous=checks,
        progress=progress,
        root=root,
        python=python,
        locations=locations,
        partial=True,
    )
    # A delivery the final check did not prove is marked at the operation it came from (a finished copy or
    # relay, or the timed-out copy a protected copy was made from), so no later attempt reuses it.
    for path, origin in origins.items():
        if path not in final.checks and locations.get(path) and not origin.get("disproved"):
            await operations.mark(origin, origin["state"], disproved=True)
    if final.ok and not (failed or relay):
        return final
    # Only what the final check proved (complete or in part) is kept: a copy found not to be the file is dropped.
    kept = dict(final.checks)
    if relay:
        return SaveResult(False, STOP_SAVE_FAILED, detail=f"{len(relay)} relay(s) not finished", checks=kept)
    if failed:
        return SaveResult(False, STOP_SAVE_FAILED, detail=f"{failed} file copies failed", checks=kept)
    return SaveResult(False, STOP_SAVE_FAILED, detail=final.detail, checks=kept)


# -- Relay of one file whose own copy timed out ------------------------------------------------------

_READ_RANGE = r"""
import os, stat, sys
root, rel, ident, offset, length = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5])
#ACCESS#
fd = open_beneath(root, rel)
BOOT = boot()
def current():
    s = os.fstat(fd)
    return "%s:%d:%d:%d:%d" % (BOOT, s.st_dev, s.st_ino, s.st_ctime_ns, s.st_mtime_ns), s
now, st = current()
if not stat.S_ISREG(st.st_mode) or now != ident: sys.exit(4)
os.lseek(fd, offset, os.SEEK_SET)
out = sys.stdout.buffer; left = length
while left:
    chunk = os.read(fd, min(left, 1 << 20))
    if not chunk: sys.exit(5)
    out.write(chunk); left -= len(chunk)
out.flush()
if current()[0] != ident: sys.exit(4)
"""

_SEND_FILE = r"""
import os, stat, sys
root, rel, ident = sys.argv[1], sys.argv[2], sys.argv[3]
#ACCESS#
fd = open_beneath(root, rel)
BOOT = boot()
def current():
    s = os.fstat(fd)
    return "%s:%d:%d:%d:%d" % (BOOT, s.st_dev, s.st_ino, s.st_ctime_ns, s.st_mtime_ns), s
now, st = current()
if not stat.S_ISREG(st.st_mode) or now != ident: sys.exit(4)
out = sys.stdout.buffer
while True:
    chunk = os.read(fd, 8 << 20)
    if not chunk: break
    out.write(chunk)
out.flush()
if current()[0] != ident: sys.exit(4)
"""

_INVENTORY, _DIGEST, _RANGE_DIGEST, _READ_RANGE, _SEND_FILE = (
    program.replace("#ACCESS#", _NODE_FILE_ACCESS)
    for program in (_INVENTORY, _DIGEST, _RANGE_DIGEST, _READ_RANGE, _SEND_FILE)
)

# One active relay per backend process, across API and scheduled Stops.
_RELAY_SLOT: asyncio.Semaphore | None = None
# Time kept back before the save deadline to record the result under the claim.
RELAY_RESERVE = timedelta(minutes=1)
# The longest wait for the relay slot after the claim's last renewal: well inside STOP_CLAIM_TTL (15 minutes).
RELAY_SLOT_WAIT = timedelta(minutes=10)


def _relay_slot() -> asyncio.Semaphore:
    global _RELAY_SLOT
    if _RELAY_SLOT is None:
        _RELAY_SLOT = asyncio.Semaphore(1)
    return _RELAY_SLOT


def _sealed(state: dict) -> str:
    import json

    from app.platform import encryption_service

    return encryption_service.encrypt(json.dumps(state)) or ""


def _unsealed(sealed: str | None) -> dict | None:
    import json

    from app.platform import encryption_service

    if not sealed:
        return None
    try:
        return json.loads(encryption_service.decrypt(sealed) or "null")
    except Exception:
        return None


async def relay_file(
    *,
    storage,
    address: str,
    keys: dict,
    source: SourceFile,
    op: dict,
    operations: Operations,
    progress: Progress,
    root: str,
    python: str,
) -> str | None:
    """Stream ``source`` from the node through the backend into ``op``'s fresh object, resuming the relay
    recorded on ``op``. Returns the object's URI once published, or None (progress kept for the next
    attempt). The relay state (a GCS session URL is a bearer credential) is stored encrypted, never logged."""
    from app.adapters.storage.relay import RelayStateInvalid
    from app.platform.shell_args import shell_join

    remaining = (progress.save_deadline - _now() - RELAY_RESERVE).total_seconds()
    # Waiting for the relay slot is not progress and never renews the claim: it is bounded by what remains
    # of the claim since its last renewal (less a margin), so the claim is still held when the slot is won.
    claim_left = (progress.last_renewed + RELAY_SLOT_WAIT - _now()).total_seconds()
    remaining = min(remaining, claim_left)
    if remaining <= 0:
        return None
    slot = _relay_slot()
    try:
        await asyncio.wait_for(slot.acquire(), timeout=remaining)
    except TimeoutError:
        return None  # the relay is owed to the next attempt, its progress kept
    try:
        # The wait for the slot may have outlasted the claim: ownership is proved again before any writer opens.
        if progress.renew is not None and not await progress.renew():  # type: ignore[operator]
            raise ClaimLost()
        dest = op["prefix"] + source.path
        resume = _unsealed(op.get("relay_state"))
        if op.get("relay_state") and resume is None:
            # The recorded handle cannot be read (another key, or damaged): its writer cannot be ended or
            # resumed, so it is never written to again; this relay starts over on a fresh operation's prefix.
            # Its handle is kept (sealed) and the operation stays an open cleanup obligation for File work.
            await operations.mark(op, "retired", cause="relay_state_unreadable", handle_unreadable=True)
            op = await operations.reserve("relay", source.path)
            op["ident"] = source.ident
            dest = op["prefix"] + source.path
        try:
            relay = await asyncio.wait_for(
                storage.open_relay(dest, source.size, resume), timeout=_bounded(STORAGE_TIMEOUT)
            )
        except RelayStateInvalid:
            # Never a second writer at the same destination: the earlier one is ended first, this operation
            # is retired, and the relay starts over on a fresh operation's own prefix.
            if resume:
                await asyncio.wait_for(storage.abandon_relay(dest, resume), timeout=_bounded(STORAGE_TIMEOUT))
            await operations.mark(op, "retired", cause="relay_invalid", relay_state=None)
            op = await operations.reserve("relay", source.path)
            op["ident"] = source.ident
            dest = op["prefix"] + source.path
            relay = await asyncio.wait_for(
                storage.open_relay(dest, source.size, None), timeout=_bounded(STORAGE_TIMEOUT)
            )
        if resume is None or op.get("relay_state") is None:
            # Recorded before any byte is sent: a writer this Stop opened is always known for cleanup.
            await operations.mark(op, "relaying", relay_state=_sealed(relay.state()))
        while relay.position < source.size:
            length = relay.next_length
            command = shell_join(
                [python, "-I", "-c", _READ_RANGE, root, source.path, source.ident, str(relay.position), str(length)]
            )
            status, data = await run_node_command(
                address, command=command, timeout=_bounded(COMMAND_TIMEOUT), max_output=length, **keys
            )
            if status != 0 or len(data) != length:
                return None  # the source changed or could not be read: it must qualify again
            before = relay.offset
            await asyncio.wait_for(relay.write(data), timeout=_bounded(STORAGE_TIMEOUT))
            if relay.offset != before:  # only confirmed progress is recorded (a spooled part is not yet)
                await operations.mark(op, "relaying", relay_state=_sealed(relay.state()))
            await progress.tick()
        await asyncio.wait_for(relay.finish(), timeout=_bounded(STORAGE_TIMEOUT))
        await operations.mark(op, "relayed", relay_state=None)
        return dest
    except TimeoutError:
        return None
    finally:
        slot.release()


async def abandon_relays(storage, operations_log: list, *, guard=None) -> int:
    """End every relay writer a finished Stop left open (a relay not ``relayed``: a multipart upload or a
    resumable session still accepting bytes). Called once the Stop is over and the VM gone, so no relay
    runs. ``guard`` (the caller's ownership) is proved before each cancellation. Returns how many were ended;
    a store failure raises and leaves the work owed."""
    ended = 0
    for op in operations_log or []:
        if op.get("kind") != "relay" or op.get("state") == "relayed":
            continue
        resume = _unsealed(op.get("relay_state"))
        if not resume or not resume.get("uri"):
            continue  # an unreadable handle stays an obligation (``unsettled_relays``), never silently dropped
        if guard is not None:
            await guard()
        # Bounded: an unanswered store raises TimeoutError and leaves the File work owed for its next pass.
        await asyncio.wait_for(storage.abandon_relay(resume["uri"], resume), timeout=_bounded(STORAGE_TIMEOUT))
        ended += 1
    return ended


def unsettled_relays(operations_log: list) -> list[str]:
    """The prefixes of relays whose writer could not be ended (an unreadable handle): left for the operator."""
    return sorted(
        str(op.get("prefix") or "")
        for op in operations_log or []
        if op.get("kind") == "relay"
        and op.get("state") != "relayed"
        and op.get("relay_state")
        and _unsealed(op.get("relay_state")) is None
    )


async def revalidate_save(
    *, address: str, keys: dict, storage, files, present: bool, progress: "Progress | None" = None
) -> str | None:
    """What changed since a proven save (None when nothing did): source membership and identity on the node,
    and each stored copy's version. Uses the node's inventory, so a new, removed or edited file is seen.
    Each stored copy read is progress: the claim is renewed through ``progress`` as reads complete."""
    progress = progress or Progress(save_deadline=datetime.max.replace(tzinfo=timezone.utc))
    try:
        status, out = await run_node_command(
            address, command=inventory_command(OUTPUTS, NODE_PYTHON), timeout=_bounded(COMMAND_TIMEOUT), **keys
        )
        if status != 0:
            return "the outputs could not be listed again"
        now_present, sources = parse_inventory(out)
    except TimeoutError:
        return "the attempt ran out of time before deletion"
    except (NodeSyncError, ValueError):
        return "the outputs could not be listed again"
    saved = {f.path: f for f in files}
    if {s.path for s in sources} != set(saved):
        return "files were added or removed"
    if any(saved[s.path].ident != s.ident or saved[s.path].size != s.size for s in sources):
        return "a file changed"
    for f in files:
        try:
            identity = await asyncio.wait_for(storage.object_identity(f.uri), timeout=_bounded(STORAGE_TIMEOUT))
        except TimeoutError:
            return "the attempt ran out of time before deletion"
        except Exception:
            return "a stored copy cannot be read"
        if identity.version != f.version:
            return "a stored copy was replaced"
        await progress.tick()  # ClaimLost propagates: a displaced Stop deletes nothing
    try:
        _bounded(1)  # a revalidation that ends past the attempt's time never authorizes deletion
    except TimeoutError:
        return "the attempt ran out of time before deletion"
    return None
