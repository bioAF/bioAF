"""In-memory stand-ins for the URL import worker's storage seam (``ImportStorage``).

``FakeImportStorage`` keeps objects with versions and custom metadata, refuses a create-only write
to an occupied key, reads exactly a pinned version, and records the largest single read an upload
asked of its source, so a test can show nothing was buffered whole. ``blobs`` shows the live
objects per bucket (``blobs[bucket][key].data``), like the GCS-shaped fake the older tests used.
"""

from __future__ import annotations

import hashlib
import itertools
from dataclasses import dataclass, field
from urllib.parse import urlparse

from app.adapters.models import DestinationExists, ObjectChanged, StorageObjectNotFound

_versions = itertools.count(1)


class StorageCrash(BaseException):
    """The backend process stops in the middle of an upload."""


@dataclass
class FakeObject:
    data: bytes
    version: str
    metadata: dict = field(default_factory=dict)
    deleted: bool = False


def _split(uri: str) -> tuple[str, str]:
    parsed = urlparse(uri)
    return parsed.netloc, parsed.path.lstrip("/")


class FakeImportStorage:
    def __init__(self, *, reports_md5: bool = True, upload_read_size: int = 64 * 1024):
        self.objects: dict[str, FakeObject] = {}
        self.reports_md5 = reports_md5
        self.upload_read_size = upload_read_size
        self.largest_upload_read = 0
        self.chunk_writes: list[tuple[str, int]] = []
        self.fail_upload_of: set[str] = set()
        self.crash_upload_of: set[str] = set()  # the process stops mid-upload (nothing is cleaned up)
        self.declared_sizes: dict[str, int | None] = {}
        self.open_sessions: dict[str, str] = {}  # handle -> uri, until completed or aborted
        self.aborted_sessions: list[str] = []

    @property
    def blobs(self) -> dict[str, dict[str, FakeObject]]:
        view: dict[str, dict[str, FakeObject]] = {}
        for uri, obj in self.objects.items():
            if obj.deleted:
                continue
            bucket, key = _split(uri)
            view.setdefault(bucket, {})[key] = obj
        return view

    def build_uri(self, bucket: str, key: str) -> str:
        return f"gs://{bucket}/{key}"

    # -- ImportStorage --------------------------------------------------------------------

    def write_chunk(self, uri: str, data: bytes) -> str:
        if uri in self.objects and not self.objects[uri].deleted:
            raise DestinationExists(uri)
        obj = FakeObject(bytes(data), f"v{next(_versions)}")
        self.objects[uri] = obj
        self.chunk_writes.append((uri, len(data)))
        return obj.version

    def read_chunk(self, uri: str, version: str, size: int) -> bytes:
        obj = self.objects.get(uri)
        if obj is None or obj.deleted:
            raise StorageObjectNotFound(uri)
        if obj.version != version or len(obj.data) != size:
            raise ObjectChanged(uri)
        return obj.data

    def remove(self, uri: str, version: str) -> None:
        obj = self.objects.get(uri)
        if obj is None or obj.deleted:
            return
        if obj.version != version:
            raise ObjectChanged(uri)
        obj.deleted = True
        del self.objects[uri]

    def upload_output(self, uri: str, reader, metadata: dict[str, str], *, size_bytes=None, on_session=None):
        """Like an adapter's forward-only upload: reports a provider session first (as S3 multipart
        does), and refuses a stream whose length differs from the declared size."""
        self.declared_sizes[uri] = size_bytes
        if on_session is not None:
            handle = f"session-{next(_versions)}"
            self.open_sessions[handle] = uri
            on_session(handle)
        if uri in self.fail_upload_of:
            raise ConnectionError("upload failed")
        if uri in self.crash_upload_of:
            raise StorageCrash()
        parts = []
        while True:
            piece = reader.read(self.upload_read_size)
            self.largest_upload_read = max(self.largest_upload_read, len(piece))
            if not piece:
                break
            parts.append(piece)
        data = b"".join(parts)
        if size_bytes is not None and len(data) != size_bytes:
            raise ValueError(f"declared {size_bytes} bytes, got {len(data)}")
        if on_session is not None:
            self.open_sessions.pop(handle, None)
        obj = FakeObject(data, f"v{next(_versions)}", dict(metadata))
        self.objects[uri] = obj
        return self.inspect(uri)

    def abort_session(self, uri: str, handle: str) -> None:
        self.aborted_sessions.append(handle)
        self.open_sessions.pop(handle, None)

    def inspect(self, uri: str):
        from app.workers.reference_importer import StoredOutput

        obj = self.objects.get(uri)
        if obj is None or obj.deleted:
            return None
        return StoredOutput(
            uri=uri,
            size_bytes=len(obj.data),
            version=obj.version,
            native_md5=hashlib.md5(obj.data).hexdigest() if self.reports_md5 else None,
            metadata=dict(obj.metadata),
        )
