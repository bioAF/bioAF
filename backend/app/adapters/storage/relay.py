"""Resumable backend-side uploads for relaying one Work Node file (step 11, stage 6).

A relay streams a file the backend reads from the node over ``bioaf-sync`` into a fresh object, in order,
in bounded chunks. Each store resumes it from its own confirmed progress: a local staging file, a GCS
resumable session (whose URL is a bearer credential: the caller keeps ``state()`` encrypted and out of
logs), or an S3 multipart upload's confirmed parts. ``finish`` publishes the object and returns its
identity; ``abort`` ends the session so nothing more can arrive.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from dataclasses import dataclass, field

from app.adapters.models import ObjectIdentity

# Chunks are a multiple of 256 KiB (GCS) and at least 5 MiB (S3 parts).
RELAY_CHUNK_BYTES = 8 * 1024 * 1024


class RelayStateInvalid(Exception):
    """The persisted relay state cannot be resumed (another object, size or session)."""


@dataclass
class RelayUpload:
    uri: str
    size: int
    offset: int = 0
    # The bytes sent per write: the store's own part rule for this size (fixed for the relay's life).
    chunk_bytes: int = RELAY_CHUNK_BYTES

    def state(self) -> dict:
        return {"uri": self.uri, "size": self.size, "offset": self.offset}

    @property
    def position(self) -> int:
        """The next source offset to send: the confirmed offset plus anything accepted but not yet stored."""
        return self.offset

    @property
    def next_length(self) -> int:
        """How many bytes the next write takes (at most the relay buffer)."""
        return min(self.chunk_bytes, self.size - self.position)

    async def write(self, data: bytes) -> None:
        raise NotImplementedError

    async def finish(self) -> ObjectIdentity:
        raise NotImplementedError

    async def abort(self) -> None:
        return None


@dataclass
class LocalRelayUpload(RelayUpload):
    """Local mode: a private staging file outside every object prefix, published create-only at the end."""

    fs: object = None
    staging: str = ""

    def state(self) -> dict:
        return {**super().state(), "staging": self.staging}

    async def write(self, data: bytes) -> None:
        def append():
            with open(self.staging, "ab") as f:
                if f.tell() != self.offset:
                    raise RelayStateInvalid("staging length differs from the confirmed offset")
                f.write(data)

        await asyncio.to_thread(append)
        self.offset += len(data)

    async def finish(self) -> ObjectIdentity:
        if self.offset != self.size:
            raise RelayStateInvalid("relay incomplete")

        def publish():
            with open(self.staging, "rb") as f:
                data = f.read()
            size, version = self.fs.write_bytes_create_only(self.uri, data)  # type: ignore[attr-defined]
            os.unlink(self.staging)
            return ObjectIdentity(uri=self.uri, size_bytes=size, version=version)

        return await asyncio.to_thread(publish)

    async def abort(self) -> None:
        try:
            os.unlink(self.staging)
        except FileNotFoundError:
            pass


def open_local_relay(fs, uri: str, size: int, resume: dict | None) -> LocalRelayUpload:
    root = os.path.join(fs._base(), ".bioaf-relay")  # type: ignore[attr-defined]
    os.makedirs(root, mode=0o700, exist_ok=True)
    staging = os.path.join(root, hashlib.sha256(uri.encode()).hexdigest())
    if resume:
        if resume.get("uri") != uri or resume.get("size") != size or resume.get("staging") != staging:
            raise RelayStateInvalid("another relay")
        offset = os.path.getsize(staging) if os.path.exists(staging) else 0
        confirmed = min(int(resume.get("offset") or 0), offset)
        with open(staging, "ab") as f:
            f.truncate(confirmed)
        return LocalRelayUpload(uri, size, confirmed, RELAY_CHUNK_BYTES, fs=fs, staging=staging)
    if os.path.exists(staging):
        os.unlink(staging)
    return LocalRelayUpload(uri, size, 0, RELAY_CHUNK_BYTES, fs=fs, staging=staging)


@dataclass
class S3RelayUpload(RelayUpload):
    """An S3 multipart upload. Each part is the shared multipart size for the object (up to 10,000 parts),
    which can exceed the relay buffer: the bytes of a part are spooled to a private temporary file as they
    arrive (at most ``RELAY_CHUNK_BYTES`` in memory) and the part is sent from it once full. Only uploaded
    parts are confirmed progress; a spooled, unsent part is read from the node again after a restart."""

    client: object = None
    bucket: str = ""
    key: str = ""
    upload_id: str = ""
    parts: list = field(default_factory=list)
    part_bytes: int = RELAY_CHUNK_BYTES
    # Set when the upload had already completed (a lost completion reply settled from the object).
    completed: ObjectIdentity | None = None
    _spool: object = None
    _spooled: int = 0

    def state(self) -> dict:
        return {**super().state(), "upload_id": self.upload_id, "parts": self.parts}

    @property
    def position(self) -> int:
        return self.offset + self._spooled

    @property
    def next_length(self) -> int:
        return min(self.chunk_bytes, self.part_bytes - self._spooled, self.size - self.position)

    async def write(self, data: bytes) -> None:
        import tempfile

        if len(data) > self.next_length:
            raise RelayStateInvalid("a write crosses the part boundary")

        if self._spool is None:
            self._spool = tempfile.TemporaryFile(prefix="bioaf-relay-")
        spool = self._spool
        await asyncio.to_thread(spool.write, data)  # type: ignore[attr-defined]
        self._spooled += len(data)
        if self._spooled < self.part_bytes and self.position < self.size:
            return
        number = len(self.parts) + 1
        length = self._spooled

        def upload():
            spool.seek(0)  # type: ignore[attr-defined]
            answer = self.client.upload_part(  # type: ignore[attr-defined]
                Bucket=self.bucket, Key=self.key, UploadId=self.upload_id, PartNumber=number, Body=spool
            )
            spool.seek(0)  # type: ignore[attr-defined]
            spool.truncate()  # type: ignore[attr-defined]
            return answer

        answer = await asyncio.to_thread(upload)
        self.parts.append({"number": number, "etag": answer["ETag"], "size": length})
        self.offset += length
        self._spooled = 0

    async def finish(self) -> ObjectIdentity:
        from botocore.exceptions import ClientError

        if self.completed is not None:
            return self.completed
        if self.offset != self.size:
            raise RelayStateInvalid("relay incomplete")
        try:
            answer = await asyncio.to_thread(
                lambda: self.client.complete_multipart_upload(  # type: ignore[attr-defined]
                    Bucket=self.bucket,
                    Key=self.key,
                    UploadId=self.upload_id,
                    MultipartUpload={"Parts": [{"PartNumber": p["number"], "ETag": p["etag"]} for p in self.parts]},
                    # Create-only: published only where no object is; never replaces one.
                    IfNoneMatch="*",
                )
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code in ("PreconditionFailed", "ConditionalRequestConflict"):
                raise RelayStateInvalid("another object holds this relay's destination") from exc
            if code != "NoSuchUpload":
                raise
            # The upload ended: an earlier completion whose reply was lost, settled from the object itself
            # (its bytes are proved range by range afterwards). Any other object at the key is not ours.
            settled = await asyncio.to_thread(
                _completed_object, self.client, self.bucket, self.key, self.uri, self.size
            )
            if settled is None:
                raise RelayStateInvalid("the upload ended without this relay's object") from exc
            return settled
        return _s3_identity(self.uri, self.size, answer)

    async def abort(self) -> None:
        await asyncio.to_thread(
            lambda: self.client.abort_multipart_upload(  # type: ignore[attr-defined]
                Bucket=self.bucket, Key=self.key, UploadId=self.upload_id
            )
        )


def _s3_identity(uri: str, size: int, answer: dict) -> ObjectIdentity:
    version = answer.get("VersionId")
    return ObjectIdentity(
        uri=uri, size_bytes=size, version=f"versionid:{version}" if version else f"etag:{answer.get('ETag', '')}"
    )


def _completed_object(client, bucket: str, key: str, uri: str, size: int) -> ObjectIdentity | None:
    """The object an ended upload left at the key when it has exactly the relay's size, else None."""
    from botocore.exceptions import ClientError

    try:
        answer = client.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in ("404", "NoSuchKey", "NotFound"):
            return None
        raise
    if int(answer.get("ContentLength") or -1) != size:
        return None
    return _s3_identity(uri, size, answer)


def _s3_relay(client, bucket, key, uri, size, *, upload_id, parts=(), completed=None) -> S3RelayUpload:
    part_bytes = _s3_part_bytes(size)
    return S3RelayUpload(
        uri,
        size,
        size if completed is not None else sum(p["size"] for p in parts),
        chunk_bytes=min(RELAY_CHUNK_BYTES, part_bytes),
        client=client,
        bucket=bucket,
        key=key,
        upload_id=upload_id,
        parts=list(parts),
        part_bytes=part_bytes,
        completed=completed,
    )


async def open_s3_relay(client, bucket: str, key: str, uri: str, size: int, resume: dict | None) -> S3RelayUpload:
    from botocore.exceptions import ClientError

    if resume:
        if resume.get("uri") != uri or resume.get("size") != size or not resume.get("upload_id"):
            raise RelayStateInvalid("another relay")
        try:
            confirmed = await asyncio.to_thread(_confirmed_parts, client, bucket, key, resume["upload_id"])
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "NoSuchUpload":
                raise
            # The upload ended (a completion whose reply was lost, or an abort): settled from the object.
            settled = await asyncio.to_thread(_completed_object, client, bucket, key, uri, size)
            if settled is None:
                raise RelayStateInvalid("the upload ended without this relay's object") from exc
            return _s3_relay(client, bucket, key, uri, size, upload_id=resume["upload_id"], completed=settled)
        parts = []
        for p in resume.get("parts") or []:  # only the leading run of parts S3 confirms with the same ETag
            if confirmed.get(p["number"]) != p["etag"]:
                break
            parts.append(p)
        return _s3_relay(client, bucket, key, uri, size, upload_id=resume["upload_id"], parts=parts)
    answer = await asyncio.to_thread(lambda: client.create_multipart_upload(Bucket=bucket, Key=key))
    return _s3_relay(client, bucket, key, uri, size, upload_id=answer["UploadId"])


async def abandon_s3_relay(client, bucket: str, key: str, resume: dict) -> None:
    """End an earlier relay's multipart upload so nothing more can arrive (an ended upload is already so)."""
    from botocore.exceptions import ClientError

    if not resume.get("upload_id"):
        return
    try:
        await asyncio.to_thread(
            lambda: client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=resume["upload_id"])
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "NoSuchUpload":
            raise


def _s3_part_bytes(size: int) -> int:
    from app.adapters.storage.s3 import multipart_part_size

    return multipart_part_size(size)


def _confirmed_parts(client, bucket: str, key: str, upload_id: str) -> dict[int, str]:
    """Every part S3 confirms for the upload (ListParts answers at most 1,000 per page)."""
    confirmed: dict[int, str] = {}
    marker = None
    while True:
        kwargs = {"Bucket": bucket, "Key": key, "UploadId": upload_id}
        if marker is not None:
            kwargs["PartNumberMarker"] = marker
        answer = client.list_parts(**kwargs)
        confirmed.update({int(p["PartNumber"]): p["ETag"] for p in answer.get("Parts", [])})
        if not answer.get("IsTruncated"):
            return confirmed
        marker = answer.get("NextPartNumberMarker")
        if marker is None:
            return confirmed


@dataclass
class GcsRelayUpload(RelayUpload):
    session_url: str = ""
    identity_reader: object = None  # async callable(uri) -> ObjectIdentity

    def state(self) -> dict:
        return {**super().state(), "session": self.session_url}

    def _put(self, data: bytes, content_range: str):
        import urllib.error
        import urllib.request

        request = urllib.request.Request(
            self.session_url, data=data, method="PUT", headers={"Content-Range": content_range}
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.status, dict(response.headers)
        except urllib.error.HTTPError as exc:
            if exc.code == 308:
                return 308, dict(exc.headers)
            raise

    async def write(self, data: bytes) -> None:
        end = self.offset + len(data) - 1
        status, headers = await asyncio.to_thread(self._put, data, f"bytes {self.offset}-{end}/{self.size}")
        if status in (200, 201):
            self.offset = end + 1
            return
        if status != 308:
            raise RelayStateInvalid(f"unexpected status {status}")
        # The session may keep only part of a chunk: progress is what it confirms, never what was sent.
        received = _range_end(headers)
        self.offset = received if received is not None else await self.confirmed_offset()

    async def finish(self) -> ObjectIdentity:
        if self.offset != self.size:
            raise RelayStateInvalid("relay incomplete")
        return await self.identity_reader(self.uri)  # type: ignore[operator]

    def _delete(self) -> int:
        """Cancel the resumable session (GCS answers 499); an ended session answers 4xx, also ended."""
        import urllib.error
        import urllib.request

        request = urllib.request.Request(self.session_url, method="DELETE")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            # Only GCS's own answers for an ended session prove nothing more can arrive (499 cancelled, 404 or
            # 410 gone); a 403 or any other error proves nothing and is raised.
            if exc.code in (404, 410, 499):
                return exc.code
            raise

    async def abort(self) -> None:
        await asyncio.to_thread(self._delete)

    async def confirmed_offset(self) -> int:
        status, headers = await asyncio.to_thread(self._put, b"", f"bytes */{self.size}")
        if status in (200, 201):
            return self.size
        received = _range_end(headers)
        return received if received is not None else 0


def _range_end(headers: dict) -> int | None:
    """The offset after the last byte a 308 answer's Range header confirms; None when it has none."""
    received = headers.get("Range") or headers.get("range")
    return int(received.rsplit("-", 1)[1]) + 1 if received else None


async def open_gcs_relay(store, uri: str, size: int, resume: dict | None) -> GcsRelayUpload:
    if resume:
        if resume.get("uri") != uri or resume.get("size") != size or not resume.get("session"):
            raise RelayStateInvalid("another relay")
        relay = GcsRelayUpload(
            uri, size, 0, RELAY_CHUNK_BYTES, session_url=resume["session"], identity_reader=store.object_identity
        )
        relay.offset = await relay.confirmed_offset()
        return relay
    url = await store.create_resumable_upload_url(uri, size_bytes=size, create_only=True)
    return GcsRelayUpload(uri, size, 0, RELAY_CHUNK_BYTES, session_url=url, identity_reader=store.object_identity)


async def abandon_gcs_relay(resume: dict) -> None:
    """Cancel an earlier relay's resumable session so nothing more can arrive at its object."""
    if not resume.get("session"):
        return
    relay = GcsRelayUpload(resume.get("uri") or "", int(resume.get("size") or 0), session_url=resume["session"])
    await relay.abort()


def abandon_local_relay(fs, resume: dict) -> None:
    """Remove an earlier local relay's staging file (nothing was published from it)."""
    root = os.path.join(fs._base(), ".bioaf-relay")  # type: ignore[attr-defined]
    staging = resume.get("staging") or ""
    if staging and os.path.dirname(staging) == root:
        try:
            os.unlink(staging)
        except FileNotFoundError:
            pass
