"""Stateful storage for Lab Document upload tests: bytes really land, or do not.

``GcsSessionStore`` is an in-memory store with GCS resumable-session semantics: a session accepts
``Content-Range`` chunks, keeps what it received, and stores the object (with a trusted native MD5,
as GCS reports ``md5Hash``) only when the last byte arrives. ``permissive_put`` models the
simulated endpoint that answers 200 to the first chunk and stores only those bytes.

``browser_send_parts`` drives the real S3 adapter's presigned part links against ``FakeS3``: each
part PUT stores its bytes and returns the part's ETag, as S3 does. A test can therefore assert the
stored object, not request counts.
"""

from __future__ import annotations

import hashlib
import itertools
from urllib.parse import parse_qs, urlparse

from app.adapters.models import (
    DIGEST_CHUNK_BYTES,
    ObjectChanged,
    ObjectDigest,
    ObjectIdentity,
    StorageObjectNotFound,
    UploadSessionGrant,
    UploadSessionState,
    UploadSessionStatus,
)
from tests.support.object_store import MemoryObjectStore, StoredObject

_sessions = itertools.count(1)


class GcsSessionStore(MemoryObjectStore):
    """MemoryObjectStore plus GCS resumable sessions and a native MD5 for each stored object."""

    def __init__(self, bucket: str = "bioaf-working-test"):
        super().__init__(ingest_bucket=bucket)
        self.sessions: dict[str, dict] = {}
        self.begun: list[dict] = []
        # False models an object storage reports no md5Hash for: bioAF must read the bytes.
        self.reports_md5 = True

    # -- adapter surface ------------------------------------------------------------------------

    def _identity(self, uri: str) -> ObjectIdentity:
        identity = super()._identity(uri)
        if not self.reports_md5:
            return identity.model_copy(update={"native_md5": None})
        return identity.model_copy(update={"native_md5": hashlib.md5(self.objects[uri].data).hexdigest()})

    async def begin_upload_session(self, uri, *, content_type="application/octet-stream", size_bytes=None, origin=None):
        url = f"https://storage.googleapis.test/upload?upload_id=SESSION-{next(_sessions)}"
        self.sessions[url] = {"uri": uri, "data": bytearray(), "state": UploadSessionState.ACTIVE}
        self.begun.append({"uri": uri, "content_type": content_type, "size_bytes": size_bytes, "origin": origin})
        return UploadSessionGrant(protocol="gcs_resumable", handle=url, url=url)

    async def finish_upload_session(self, uri, handle, parts) -> None:
        return None

    async def inspect_upload_session(self, uri, handle) -> UploadSessionStatus:
        session = self.sessions.get(handle)
        if session is None:
            return UploadSessionStatus(state=UploadSessionState.ENDED)
        return UploadSessionStatus(state=session["state"], received_bytes=len(session["data"]))

    async def cancel_upload_session(self, uri, handle) -> UploadSessionStatus:
        session = self.sessions.get(handle)
        if session is None or session["state"] is UploadSessionState.ACTIVE:
            if session is not None:
                session["state"] = UploadSessionState.ENDED
            return UploadSessionStatus(state=UploadSessionState.ENDED)
        return UploadSessionStatus(state=session["state"])

    async def stream_md5(self, identity: ObjectIdentity, *, chunk_size=DIGEST_CHUNK_BYTES, on_progress=None):
        obj = self.objects.get(identity.uri)
        if obj is None:
            raise StorageObjectNotFound(identity.uri)
        if obj.version != identity.version or len(obj.data) != identity.size_bytes:
            raise ObjectChanged(identity.uri)
        return ObjectDigest(
            uri=identity.uri,
            hex=hashlib.md5(obj.data).hexdigest(),
            size_bytes=len(obj.data),
            version=obj.version,
            method="streamed",
        )

    async def write_bytes(self, uri, data, *, content_type=None) -> None:
        self.put(uri, data)

    # -- the browser ----------------------------------------------------------------------------

    def put_chunk(self, url: str, start: int, data: bytes, total: int) -> int:
        """One ``Content-Range`` PUT. Returns 308 (keep sending) or 200 (the object is stored)."""
        session = self.sessions[url]
        assert session["state"] is UploadSessionState.ACTIVE
        assert start == len(session["data"]), "chunks must continue where storage stopped"
        session["data"].extend(data)
        if len(session["data"]) == total:
            self._store(url)
            return 200
        return 308

    def send_file(self, url: str, data: bytes, chunk: int = 8 * 1024 * 1024) -> None:
        for start in range(0, len(data), chunk):
            self.put_chunk(url, start, data[start : start + chunk], len(data))

    def permissive_put(self, url: str, data: bytes, chunk: int = 8 * 1024 * 1024) -> int:
        """The simulated endpoint that answers 200 to the first chunk and stores only it."""
        session = self.sessions[url]
        session["data"].extend(data[:chunk])
        self._store(url)
        return 200

    def _store(self, url: str) -> None:
        session = self.sessions[url]
        self.objects[session["uri"]] = StoredObject(bytes(session["data"]))
        session["state"] = UploadSessionState.COMPLETED


def browser_send_parts(fake_s3, urls: dict, data: bytes, part_size: int) -> list[dict]:
    """PUT each part to its presigned link on ``FakeS3``; returns the manifest the browser reports."""
    parts = []
    for number in sorted(int(n) for n in urls):
        query = parse_qs(urlparse(urls[str(number)] if str(number) in urls else urls[number]).query)
        body = data[(number - 1) * part_size : number * part_size]
        answer = fake_s3.upload_part(
            Bucket=query["Bucket"][0],
            Key=query["Key"][0],
            UploadId=query["UploadId"][0],
            PartNumber=number,
            Body=body,
        )
        parts.append({"number": number, "etag": answer["ETag"]})
    return parts
