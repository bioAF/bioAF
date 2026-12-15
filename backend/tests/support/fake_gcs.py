"""A small in-memory Cloud Storage that honours generations and preconditions.

Enough of the google-cloud-storage surface for the conditional storage paths (``Blob.rewrite`` with
``if_generation_match`` / ``if_source_generation_match``, generation-pinned reads and deletes,
``reload``/``exists``) to behave like the service: a precondition that does not hold raises
``PreconditionFailed`` and changes nothing. Mocks that only assert a keyword were passed cannot show
that a second writer is refused; this can.
"""

from __future__ import annotations

import base64
import hashlib
import itertools
import threading
from dataclasses import dataclass, field

from google.api_core.exceptions import Forbidden, InternalServerError, NotFound, PreconditionFailed

_generations = itertools.count(1_000)


@dataclass
class StoredBlob:
    data: bytes
    generation: int
    metadata: dict | None = None
    content_type: str | None = None


@dataclass
class FakeGcs:
    objects: dict[tuple[str, str], StoredBlob] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    rewrite_calls: list[dict] = field(default_factory=list)
    delete_calls: list[dict] = field(default_factory=list)
    # The timeout and retry each listing was given.
    list_calls: list[dict] = field(default_factory=list)
    # Rewrite answers in this many steps (continuation tokens) before finishing.
    rewrite_steps: int = 2
    # Called inside rewrite before the destination precondition is checked (a racing writer).
    before_publish: object = None
    # Called inside rewrite right after the destination was stored (a writer racing the reply).
    after_publish: object = None
    # Object versioning: a replaced or deleted live object is kept as a noncurrent generation.
    versioning: bool = False
    noncurrent: list[tuple[str, str, StoredBlob]] = field(default_factory=list)
    # Generation-targeted deletes refused by retention (403) or failing (500): (key, generation).
    retained: set[tuple[str, int]] = field(default_factory=set)
    failing: set[tuple[str, int]] = field(default_factory=set)
    # A listing error to raise (an exception instance).
    list_error: Exception | None = None
    # Each bucket's soft-delete retention in seconds (absent: none), and an error reading bucket
    # metadata to raise (an exception instance).
    soft_delete_seconds: dict[str, int] = field(default_factory=dict)
    # Generation-targeted deletes GCS applies whose answer is then lost (raises ConnectionError).
    lose_replies: int = 0
    bucket_read_error: Exception | None = None
    # Object reads ("read") and live-name deletes ("delete") refused with 403 Forbidden.
    denied: set[str] = field(default_factory=set)
    # Live-name deletes GCS applies whose answer is then lost (raises ConnectionError).
    lose_current_delete_replies: int = 0

    def put(self, bucket: str, key: str, data: bytes, *, metadata=None, content_type=None) -> StoredBlob:
        stored = StoredBlob(data, next(_generations), dict(metadata) if metadata else None, content_type)
        old = self.objects.get((bucket, key))
        if old is not None and self.versioning:
            self.noncurrent.append((bucket, key, old))
        self.objects[(bucket, key)] = stored
        return stored

    def get(self, bucket: str, key: str) -> StoredBlob | None:
        return self.objects.get((bucket, key))

    def bucket(self, name: str) -> "FakeBucket":
        return FakeBucket(self, name)


class FakeBucket:
    def __init__(self, gcs: FakeGcs, name: str):
        self.gcs, self.name = gcs, name

    def blob(self, key: str, generation: int | None = None) -> "FakeBlob":
        return FakeBlob(self.gcs, self.name, key, generation)

    def list_blobs(
        self,
        prefix: str = "",
        delimiter=None,
        versions=False,
        max_results=None,
        page_token=None,
        page_size=None,
        timeout=None,
        retry=None,
    ):
        """Objects under ``prefix`` in key order; with ``versions`` noncurrent generations too (each
        with ``time_deleted`` set). ``page_size`` answers one page at a time with a token."""
        self.gcs.list_calls.append({"versions": versions, "timeout": timeout, "retry": retry})
        if self.gcs.list_error is not None:
            raise self.gcs.list_error
        blobs = []
        for (bucket, key), stored in sorted(self.gcs.objects.items()):
            if bucket == self.name and key.startswith(prefix):
                blob = FakeBlob(self.gcs, bucket, key, None)
                blob.reload()
                blob.time_created = None
                blob.time_deleted = None
                blobs.append(blob)
        if versions:
            for bucket, key, stored in self.gcs.noncurrent:
                if bucket == self.name and key.startswith(prefix):
                    blob = FakeBlob(self.gcs, bucket, key, stored.generation)
                    blob.size, blob.time_created, blob.time_deleted = len(stored.data), None, "archived"
                    blobs.append(blob)
            blobs.sort(key=lambda b: (b.name, -(b.generation or 0)))
        if page_size is None:
            return blobs[:max_results] if max_results is not None else blobs
        # Like the service, a token resumes after the last entry returned, so entries deleted
        # meanwhile never shift what the next page holds.
        if page_token:
            last_name, last_gen = page_token.rsplit("#", 1)
            order = (last_name, -int(last_gen))
            blobs = [b for b in blobs if (b.name, -(b.generation or 0)) > order]
        page = blobs[:page_size]
        more = len(blobs) > page_size
        return _Pages(page, f"{page[-1].name}#{page[-1].generation}" if more else None)


class _Pages(list):
    """One page of a listing with the service's continuation token (``.pages`` / ``next_page_token``)."""

    def __init__(self, items, next_token):
        super().__init__(items)
        self.next_page_token = next_token

    @property
    def pages(self):
        yield list(self)


class FakeBlob:
    def __init__(self, gcs: FakeGcs, bucket: str, key: str, generation: int | None):
        self.gcs, self.bucket_name, self.name, self._pinned = gcs, bucket, key, generation
        self.metadata: dict | None = None
        self.content_type: str | None = None
        self.generation: int | None = generation
        self.size: int | None = None
        self.md5_hash: str | None = None
        self.storage_class = "STANDARD"
        self.updated = None
        self._rewrite_progress = 0

    def generate_signed_url(self, version="v4", expiration=None, method="GET", generation=None, **_kw) -> str:
        """A link that names exactly what was signed (bucket, key, method and any pinned generation)."""
        pinned = f"&generation={generation}" if generation is not None else ""
        return f"https://fake-gcs.test/{self.bucket_name}/{self.name}?method={method}{pinned}"

    def _current(self) -> StoredBlob | None:
        stored = self.gcs.get(self.bucket_name, self.name)
        if stored is None or (self._pinned is not None and stored.generation != self._pinned):
            return None
        return stored

    def exists(self) -> bool:
        return self._current() is not None

    def reload(self, **_kw) -> None:
        if "read" in self.gcs.denied:
            raise Forbidden("read refused")
        stored = self._current()
        if stored is None:
            raise NotFound("no such object")
        self.generation = stored.generation
        self.size = len(stored.data)
        self.md5_hash = base64.b64encode(hashlib.md5(stored.data).digest()).decode()
        self.metadata = dict(stored.metadata) if stored.metadata else None
        self.content_type = stored.content_type

    def download_as_bytes(self, start=None, end=None, if_generation_match=None, **_kw) -> bytes:
        if "read" in self.gcs.denied:
            raise Forbidden("read refused")
        stored = self._current()
        if stored is None:
            raise NotFound("no such object")
        if if_generation_match is not None and stored.generation != if_generation_match:
            raise PreconditionFailed("generation does not match")
        return stored.data[start : None if end is None else end + 1] if start is not None else stored.data

    def upload_from_string(self, data, content_type=None, if_generation_match=None, **_kw) -> None:
        if isinstance(data, str):
            data = data.encode()
        with self.gcs.lock:
            existing = self.gcs.get(self.bucket_name, self.name)
            if if_generation_match == 0 and existing is not None:
                raise PreconditionFailed("object exists")
            if if_generation_match not in (None, 0) and (
                existing is None or existing.generation != if_generation_match
            ):
                raise PreconditionFailed("generation does not match")
            stored = self.gcs.put(self.bucket_name, self.name, data, metadata=self.metadata, content_type=content_type)
        self.generation, self.size = stored.generation, len(stored.data)

    def delete(self, if_generation_match: int | None = None, timeout=None, retry=None) -> None:
        if self._pinned is None and "delete" in self.gcs.denied:
            raise Forbidden("delete refused")
        self._delete(if_generation_match, timeout, retry)
        if self._pinned is None:
            with self.gcs.lock:
                lost = self.gcs.lose_current_delete_replies > 0
                if lost:
                    self.gcs.lose_current_delete_replies -= 1
            if lost:
                raise ConnectionError("reply lost")
        if self._pinned is not None:
            with self.gcs.lock:
                lost = self.gcs.lose_replies > 0
                if lost:
                    self.gcs.lose_replies -= 1
            if lost:
                raise ConnectionError("reply lost")

    def _delete(self, if_generation_match: int | None, timeout, retry) -> None:
        with self.gcs.lock:
            self.gcs.delete_calls.append(
                {
                    "key": self.name,
                    "if_generation_match": if_generation_match,
                    "generation": self._pinned,
                    "timeout": timeout,
                    "retry": retry,
                }
            )
            if self._pinned is not None:
                if (self.name, self._pinned) in self.gcs.retained:
                    raise Forbidden("object is under retention")
                if (self.name, self._pinned) in self.gcs.failing:
                    raise InternalServerError("backend error")
                for entry in self.gcs.noncurrent:
                    if entry[:2] == (self.bucket_name, self.name) and entry[2].generation == self._pinned:
                        self.gcs.noncurrent.remove(entry)
                        return
            stored = self._current()
            if stored is None:
                raise NotFound("no such object")
            if if_generation_match is not None and stored.generation != if_generation_match:
                raise PreconditionFailed("generation does not match")
            del self.gcs.objects[(self.bucket_name, self.name)]
            if self.gcs.versioning and self._pinned is None:
                self.gcs.noncurrent.append((self.bucket_name, self.name, stored))

    def rewrite(self, source: "FakeBlob", token=None, if_generation_match=None, if_source_generation_match=None, **kw):
        self.gcs.rewrite_calls.append(
            {
                "source": (source.bucket_name, source.name),
                "token": token,
                "if_generation_match": if_generation_match,
                "if_source_generation_match": if_source_generation_match,
                "metadata": self.metadata,
                "content_type": self.content_type,
            }
        )
        self._rewrite_progress += 1
        src = self.gcs.get(source.bucket_name, source.name)
        if src is None:
            raise NotFound("no source object")
        if if_source_generation_match is not None and src.generation != if_source_generation_match:
            raise PreconditionFailed("source generation does not match")
        if self._rewrite_progress < self.gcs.rewrite_steps:
            return f"token-{self._rewrite_progress}", len(src.data) // 2, len(src.data)
        if callable(self.gcs.before_publish):
            self.gcs.before_publish()
        with self.gcs.lock:
            existing = self.gcs.get(self.bucket_name, self.name)
            if if_generation_match == 0 and existing is not None:
                raise PreconditionFailed("destination exists")
            if if_generation_match not in (None, 0) and (
                existing is None or existing.generation != if_generation_match
            ):
                raise PreconditionFailed("destination generation does not match")
            stored = self.gcs.put(
                self.bucket_name,
                self.name,
                src.data,
                metadata=self.metadata if self.metadata is not None else src.metadata,
                content_type=self.content_type if self.content_type is not None else src.content_type,
            )
        self.generation, self.size = stored.generation, len(stored.data)
        if callable(self.gcs.after_publish):
            self.gcs.after_publish()
        return None, len(src.data), len(src.data)


class FakeBucketMetadata:
    def __init__(self, name: str, retention_seconds: int | None):
        self.name = name
        self.soft_delete_policy = type("SoftDeletePolicy", (), {"retention_duration_seconds": retention_seconds})()


class FakeClient:
    def __init__(self, gcs: FakeGcs):
        self.gcs = gcs

    def bucket(self, name: str) -> FakeBucket:
        return self.gcs.bucket(name)

    def get_bucket(self, name: str, timeout=None, retry=None) -> FakeBucketMetadata:
        if self.gcs.bucket_read_error is not None:
            raise self.gcs.bucket_read_error
        return FakeBucketMetadata(name, self.gcs.soft_delete_seconds.get(name, 0))
