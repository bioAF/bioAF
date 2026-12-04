"""Ordered whole-object MD5 shared by every storage backend (01B.2).

A backend supplies a blocking ``read(n)`` over exactly one object version and a ``close``. Each
chunk is read and hashed in a worker thread, in order, so a large FASTQ never blocks the event loop
and nothing is staged on the host. The byte count must equal the identity's size, or the object
changed under the read. The stream is closed on every exit, cancellation included.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import re
from collections.abc import Awaitable, Callable
from typing import Any

from app.adapters.models import DIGEST_CHUNK_BYTES, ObjectChanged, ObjectDigest
from app.exceptions import ValidationError

Progress = Callable[[int], Awaitable[None]]

_HEX_MD5 = re.compile(r"^[0-9a-f]{32}$")


def normalize_md5(value: Any, *, allow_base64: bool = False) -> str:
    """Lowercase 32-character hex MD5, or ValidationError.

    ``allow_base64`` accepts the base64 form GCS reports (``md5Hash``); an explicit expectation from a
    caller or CSV must already be hex.
    """
    if isinstance(value, str):
        candidate = value.strip().lower()
        if _HEX_MD5.match(candidate):
            return candidate
        if allow_base64:
            try:
                raw = base64.b64decode(value.strip(), validate=True)
            except (binascii.Error, ValueError):
                raw = b""
            if len(raw) == 16:
                return raw.hex()
    raise ValidationError("MD5 checksum must be 32 hexadecimal characters")


async def ordered_md5(
    read: Callable[[int], bytes],
    close: Callable[[], None],
    *,
    uri: str,
    version: str,
    expected_size: int,
    chunk_size: int = DIGEST_CHUNK_BYTES,
    on_progress: Progress | None = None,
) -> ObjectDigest:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    digest = hashlib.md5(usedforsecurity=False)
    done = 0

    def step() -> int:
        chunk = read(chunk_size)
        if chunk:
            digest.update(chunk)
        return len(chunk)

    try:
        while True:
            n = await asyncio.to_thread(step)
            if n == 0:
                break
            done += n
            if done > expected_size:
                raise ObjectChanged(uri)
            if on_progress is not None:
                await on_progress(done)
    finally:
        try:
            close()
        except Exception:
            pass
    if done != expected_size:
        raise ObjectChanged(uri)
    return ObjectDigest(uri=uri, hex=digest.hexdigest(), size_bytes=done, version=version, method="streamed")


def read_exact(read: Callable[[int], bytes], close: Callable[[], None], *, uri: str, expected_size: int) -> bytes:
    """All bytes of one pinned version, in order (blocking; run it in a thread). A version that turns
    out shorter or longer than ``expected_size`` is ObjectChanged, never other bytes."""
    parts: list[bytes] = []
    done = 0
    try:
        while True:
            chunk = read(min(DIGEST_CHUNK_BYTES, max(1, expected_size - done + 1)))
            if not chunk:
                break
            done += len(chunk)
            if done > expected_size:
                raise ObjectChanged(uri)
            parts.append(chunk)
    finally:
        try:
            close()
        except Exception:
            pass
    if done != expected_size:
        raise ObjectChanged(uri)
    return b"".join(parts)


def is_seekable(file_obj) -> bool:
    """Whether an upload source can be rewound: a file or buffer can; a decompressor or archive member
    reader cannot, and must be read forward once."""
    probe = getattr(file_obj, "seekable", None)
    if probe is None:
        return hasattr(file_obj, "seek")
    try:
        return bool(probe())
    except (OSError, ValueError):
        return False


class ForwardStream:
    """A forward-only upload source as the provider SDKs require it.

    Both SDKs read with ``read(n)`` and take a short read as the end of the object (boto3 sends it as
    the last part; the GCS resumable upload finalizes), and GCS asks for ``tell()``. A decompressor, an
    archive member, or a chunked reader returns short reads at its own boundaries, so each ``read(n)``
    here keeps reading until it has ``n`` bytes or the source is exhausted, and ``tell()`` is the number
    of bytes handed out. Never rewinds."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self._pos = 0
        self._eof = False

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def tell(self) -> int:
        return self._pos

    def read(self, size: int | None = -1) -> bytes:
        parts: list[bytes] = []
        want = -1 if size is None or size < 0 else size
        got = 0
        while not self._eof and (want < 0 or got < want):
            piece = self._inner.read(DIGEST_CHUNK_BYTES if want < 0 else want - got)
            if not piece:
                self._eof = True
                break
            parts.append(piece)
            got += len(piece)
        self._pos += got
        return b"".join(parts)

    def close(self) -> None:
        return None
