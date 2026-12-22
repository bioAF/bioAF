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
    client: object = None
    bucket: str = ""
    key: str = ""
    upload_id: str = ""
    parts: list = field(default_factory=list)

    def state(self) -> dict:
        return {**super().state(), "upload_id": self.upload_id, "parts": self.parts}

    async def write(self, data: bytes) -> None:
        number = len(self.parts) + 1
        answer = await asyncio.to_thread(
            lambda: self.client.upload_part(  # type: ignore[attr-defined]
                Bucket=self.bucket, Key=self.key, UploadId=self.upload_id, PartNumber=number, Body=data
            )
        )
        self.parts.append({"number": number, "etag": answer["ETag"], "size": len(data)})
        self.offset += len(data)

    async def finish(self) -> ObjectIdentity:
        from botocore.exceptions import ClientError

        if self.offset != self.size:
            raise RelayStateInvalid("relay incomplete")
        try:
            answer = await asyncio.to_thread(
                lambda: self.client.complete_multipart_upload(  # type: ignore[attr-defined]
                    Bucket=self.bucket,
                    Key=self.key,
                    UploadId=self.upload_id,
                    MultipartUpload={"Parts": [{"PartNumber": p["number"], "ETag": p["etag"]} for p in self.parts]},
                )
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "NoSuchUpload":
                raise
            # The upload ended: an earlier completion whose reply was lost, settled from the object itself
            # (its bytes are proved range by range afterwards). Any other object at the key is not ours.
            answer = await asyncio.to_thread(
                lambda: self.client.head_object(Bucket=self.bucket, Key=self.key)  # type: ignore[attr-defined]
            )
            if int(answer.get("ContentLength") or -1) != self.size:
                raise RelayStateInvalid("the upload ended without this relay's object") from exc
        version = answer.get("VersionId")
        return ObjectIdentity(
            uri=self.uri,
            size_bytes=self.size,
            version=f"versionid:{version}" if version else f"etag:{answer.get('ETag', '')}",
        )

    async def abort(self) -> None:
        await asyncio.to_thread(
            lambda: self.client.abort_multipart_upload(  # type: ignore[attr-defined]
                Bucket=self.bucket, Key=self.key, UploadId=self.upload_id
            )
        )


async def open_s3_relay(client, bucket: str, key: str, uri: str, size: int, resume: dict | None) -> S3RelayUpload:
    if resume:
        if resume.get("uri") != uri or resume.get("size") != size or not resume.get("upload_id"):
            raise RelayStateInvalid("another relay")
        confirmed = await asyncio.to_thread(_confirmed_parts, client, bucket, key, resume["upload_id"])
        parts = []
        for p in resume.get("parts") or []:  # only the leading run of parts S3 confirms with the same ETag
            if confirmed.get(p["number"]) != p["etag"]:
                break
            parts.append(p)
        return S3RelayUpload(
            uri,
            size,
            sum(p["size"] for p in parts),
            chunk_bytes=_s3_part_bytes(size),
            client=client,
            bucket=bucket,
            key=key,
            upload_id=resume["upload_id"],
            parts=parts,
        )
    answer = await asyncio.to_thread(lambda: client.create_multipart_upload(Bucket=bucket, Key=key))
    return S3RelayUpload(
        uri,
        size,
        0,
        chunk_bytes=_s3_part_bytes(size),
        client=client,
        bucket=bucket,
        key=key,
        upload_id=answer["UploadId"],
    )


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
    url = await store.create_resumable_upload_url(uri, size_bytes=size)
    return GcsRelayUpload(uri, size, 0, RELAY_CHUNK_BYTES, session_url=url, identity_reader=store.object_identity)
