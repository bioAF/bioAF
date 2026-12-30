"""A small in-memory S3 that honours the conditional headers bioAF relies on.

``IfNoneMatch="*"`` on CopyObject and CompleteMultipartUpload, ``CopySourceIfMatch`` and
``VersionId`` on the source, ``IfMatch``/``VersionId`` on HeadObject and DeleteObject. A condition
that does not hold raises the ``ClientError`` S3 returns (412 PreconditionFailed, 404) and changes
nothing; aborted multipart uploads never publish.
"""

from __future__ import annotations

import hashlib
import itertools
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from botocore.exceptions import ClientError

_ids = itertools.count(1)
_ticks = itertools.count(1)


def _now() -> datetime:
    """Strictly increasing whole-second times, as S3 reports LastModified."""
    return datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=next(_ticks))


def _error(code: str, status: int, op: str) -> ClientError:
    return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, op)


@dataclass
class S3Object:
    data: bytes
    metadata: dict
    content_type: str | None
    version_id: str | None
    etag: str
    last_modified: datetime = field(default_factory=_now)


@dataclass
class FakeS3:
    versioning: bool = True
    # Versioning suspended after objects were written: their versions are kept, the bucket reports Suspended.
    suspended: bool = False
    objects: dict[tuple[str, str], S3Object] = field(default_factory=dict)
    noncurrent: list[tuple[str, str, S3Object]] = field(default_factory=list)
    uploads: dict[str, dict] = field(default_factory=dict)
    aborted: list[str] = field(default_factory=list)
    calls: list[tuple[str, dict]] = field(default_factory=list)
    before_publish: object = None
    # Make the next N deletes fail with a 500.
    fail_deletes: int = 0
    # Delete markers a versioned bucket keeps for keys deleted without a version: (bucket, key, version_id).
    markers: list[tuple[str, str, str]] = field(default_factory=list)
    # DeleteObjects answers for specific (key, version_id): an S3 error code per item.
    item_errors: dict[tuple[str, str], str] = field(default_factory=dict)
    # A whole-call error code for ListObjectVersions / DeleteObjects.
    list_error: str | None = None
    batch_error: str | None = None
    # The AWS account owning each bucket. A call naming a different ExpectedBucketOwner is refused
    # with 403 AccessDenied, as S3 does; a bucket absent here accepts any expected owner.
    owners: dict[str, str] = field(default_factory=dict)
    # Operations ("GetObject", "DeleteObject") refused with 403 AccessDenied.
    denied: set[str] = field(default_factory=set)
    # Unversioned-name deletes S3 applies whose answer is then lost (the SDK raises ReadTimeoutError).
    lose_delete_replies: int = 0
    # PutObject requests S3 applies whose answer is then lost (the SDK raises ReadTimeoutError).
    lose_put_replies: int = 0

    def _check_owner(self, bucket: str, expected: str | None, op: str) -> None:
        owner = self.owners.get(bucket)
        if expected is not None and owner is not None and owner != expected:
            raise _error("AccessDenied", 403, op)

    def put(self, bucket, key, data: bytes, metadata=None, content_type=None, multipart=False) -> S3Object:
        etag = f'"{hashlib.md5(data).hexdigest()}{"-2" if multipart else ""}"'
        old = self.objects.get((bucket, key))
        if old is not None and self.versioning:
            self.noncurrent.append((bucket, key, old))
        obj = S3Object(data, dict(metadata or {}), content_type, f"v{next(_ids)}" if self.versioning else None, etag)
        self.objects[(bucket, key)] = obj
        return obj

    def _head(self, obj: S3Object) -> dict:
        resp = {
            "ContentLength": len(obj.data),
            "ETag": obj.etag,
            "LastModified": obj.last_modified,
            "Metadata": dict(obj.metadata),
            "ServerSideEncryption": "AES256",
        }
        if obj.content_type:
            resp["ContentType"] = obj.content_type
        if obj.version_id:
            resp["VersionId"] = obj.version_id
        return resp

    def _version(self, bucket, key, version_id) -> S3Object | None:
        """The stored object version ``version_id`` names (``"null"``: the one written unversioned)."""

        def own(o):
            return o.version_id == version_id or (version_id == "null" and o.version_id is None)

        obj = self.objects.get((bucket, key))
        if obj is not None and own(obj):
            return obj
        return next((o for b, k, o in self.noncurrent if (b, k) == (bucket, key) and own(o)), None)

    def _find(self, bucket, key, version_id=None) -> S3Object | None:
        obj = self.objects.get((bucket, key))
        if version_id is None:
            return obj
        if obj is not None and obj.version_id == version_id:
            return obj
        for b, k, old in self.noncurrent:
            if (b, k) == (bucket, key) and old.version_id == version_id:
                return old
        return None

    # -- client surface ---------------------------------------------------------------------

    def get_bucket_versioning(self, Bucket, ExpectedBucketOwner=None):
        self.calls.append(("get_bucket_versioning", {"Bucket": Bucket}))
        # As the SDK answers: "Enabled" while versioning is on; a bucket never versioned has no Status.
        if self.suspended:
            return {"Status": "Suspended"}
        return {"Status": "Enabled"} if self.versioning else {}

    def head_object(self, Bucket, Key, VersionId=None, IfMatch=None, ExpectedBucketOwner=None):
        self.calls.append(("head_object", {"Key": Key, "VersionId": VersionId, "IfMatch": IfMatch}))
        self._check_owner(Bucket, ExpectedBucketOwner, "HeadObject")
        if VersionId is not None and (Bucket, Key, VersionId) in self.markers:
            # S3 answers a HEAD of a delete marker version with 405 and x-amz-delete-marker: true.
            raise ClientError(
                {
                    "Error": {"Code": "405"},
                    "ResponseMetadata": {"HTTPStatusCode": 405, "HTTPHeaders": {"x-amz-delete-marker": "true"}},
                },
                "HeadObject",
            )
        obj = self._version(Bucket, Key, VersionId) if VersionId is not None else self._find(Bucket, Key)
        if obj is None:
            raise _error("404", 404, "HeadObject")
        if IfMatch is not None and IfMatch != obj.etag:
            raise _error("412", 412, "HeadObject")
        return self._head(obj)

    def _source(self, CopySource, CopySourceIfMatch, op):
        src = self._find(CopySource["Bucket"], CopySource["Key"], CopySource.get("VersionId"))
        if src is None:
            raise _error("NoSuchKey", 404, op)
        if CopySourceIfMatch is not None and CopySourceIfMatch != src.etag:
            raise _error("PreconditionFailed", 412, op)
        return src

    def copy_object(self, Bucket, Key, CopySource, CopySourceIfMatch=None, IfNoneMatch=None, **kw):
        self.calls.append(("copy_object", {"Key": Key, "IfNoneMatch": IfNoneMatch, **kw}))
        src = self._source(CopySource, CopySourceIfMatch, "CopyObject")
        if callable(self.before_publish):
            self.before_publish()
        if IfNoneMatch == "*" and (Bucket, Key) in self.objects:
            raise _error("PreconditionFailed", 412, "CopyObject")
        obj = self.put(Bucket, Key, src.data, kw.get("Metadata", src.metadata), kw.get("ContentType", src.content_type))
        # What S3 answers: the published version (when versioned) and its ETag.
        resp: dict = {"CopyObjectResult": {"ETag": obj.etag}}
        if obj.version_id:
            resp["VersionId"] = obj.version_id
        return resp

    def put_object(self, Bucket, Key, Body, ContentType=None, Metadata=None, IfNoneMatch=None, **kw):
        self.calls.append(("put_object", {"Key": Key, "IfNoneMatch": IfNoneMatch, **kw}))
        if callable(self.before_publish):
            self.before_publish()
        if IfNoneMatch == "*" and (Bucket, Key) in self.objects:
            raise _error("PreconditionFailed", 412, "PutObject")
        data = bytes(Body) if isinstance(Body, (bytes, bytearray)) else Body.read()
        obj = self.put(Bucket, Key, data, Metadata, ContentType)
        if self.lose_put_replies:
            from botocore.exceptions import ReadTimeoutError

            self.lose_put_replies -= 1
            raise ReadTimeoutError(endpoint_url=f"https://{Bucket}.s3.amazonaws.com/{Key}")
        resp = {"ETag": obj.etag}
        if obj.version_id:
            resp["VersionId"] = obj.version_id
        return resp

    def upload_fileobj(self, Fileobj, Bucket, Key, ExtraArgs=None, Config=None, **_kw):
        """boto3's managed upload: reads the source in pieces (never seeking a stream that cannot), and
        publishes it multipart when it reaches 8 MiB, as boto3 does."""
        extra = ExtraArgs or {}
        self.calls.append(("upload_fileobj", {"Key": Key, "Config": Config, **extra}))
        piece = getattr(Config, "multipart_chunksize", 8 * 1024 * 1024)
        parts = []
        while True:
            chunk = Fileobj.read(piece)
            if not chunk:
                break
            parts.append(chunk)
        data = b"".join(parts)
        self.put(
            Bucket,
            Key,
            data,
            extra.get("Metadata"),
            extra.get("ContentType"),
            multipart=len(data) >= 8 * 1024 * 1024,
        )

    def get_object(self, Bucket, Key, VersionId=None, IfMatch=None, **kw):
        import io

        self.calls.append(("get_object", {"Key": Key, "VersionId": VersionId}))
        if "GetObject" in self.denied:
            raise _error("AccessDenied", 403, "GetObject")
        obj = self._find(Bucket, Key, VersionId)
        if obj is None:
            raise _error("NoSuchKey", 404, "GetObject")
        if IfMatch is not None and IfMatch != obj.etag:
            raise _error("PreconditionFailed", 412, "GetObject")
        return {**self._head(obj), "Body": io.BytesIO(obj.data)}

    def get_paginator(self, op):
        fake = self

        class Paginator:
            def paginate(self, Bucket, Prefix="", **kw):
                assert op == "list_objects_v2", op
                contents = [
                    {"Key": k, "Size": len(o.data), "ETag": o.etag}
                    for (b, k), o in sorted(fake.objects.items())
                    if b == Bucket and k.startswith(Prefix)
                ]
                yield {"Contents": contents}

        return Paginator()

    def create_multipart_upload(self, Bucket, Key, Metadata=None, ContentType=None, **kw):
        upload_id = f"mpu-{next(_ids)}"
        self.uploads[upload_id] = {"key": (Bucket, Key), "parts": {}, "metadata": Metadata, "ct": ContentType}
        return {"UploadId": upload_id}

    def upload_part_copy(self, Bucket, Key, UploadId, PartNumber, CopySource, CopySourceIfMatch, CopySourceRange):
        src = self._source(CopySource, CopySourceIfMatch, "UploadPartCopy")
        start, end = (int(x) for x in CopySourceRange.removeprefix("bytes=").split("-"))
        self.uploads[UploadId]["parts"][PartNumber] = src.data[start : end + 1]
        return {"CopyPartResult": {"ETag": f'"p{PartNumber}"'}}

    def generate_presigned_url(self, ClientMethod, Params=None, ExpiresIn=None, **_kw):
        """A link that names exactly what was signed, so the test browser can PUT to it."""
        from urllib.parse import urlencode

        return f"https://fake-s3.test/{ClientMethod}?{urlencode(Params or {})}"

    def upload_part(self, Bucket, Key, UploadId, PartNumber, Body):
        """What a browser PUT to a presigned part link does: store the part, answer its ETag."""
        upload = self.uploads.get(UploadId)
        if upload is None or upload["key"] != (Bucket, Key):
            raise _error("NoSuchUpload", 404, "UploadPart")
        data = bytes(Body) if isinstance(Body, (bytes, bytearray)) else Body.read()
        etag = f'"{hashlib.md5(data).hexdigest()}"'
        upload["parts"][PartNumber] = data
        upload.setdefault("etags", {})[PartNumber] = etag
        return {"ETag": etag}

    def list_parts(self, Bucket, Key, UploadId, PartNumberMarker=None, **_kw):
        upload = self.uploads.get(UploadId)
        if upload is None:
            raise _error("NoSuchUpload", 404, "ListParts")
        return {
            "Parts": [{"PartNumber": n, "Size": len(d)} for n, d in sorted(upload["parts"].items())],
            "IsTruncated": False,
        }

    def copy(self, CopySource, Bucket, Key, **_kw):
        """The managed transfer: a copy of 8 MiB or more is multipart (no MD5 ETag), as boto3's is."""
        src = self._source(CopySource, None, "CopyObject")
        self.put(Bucket, Key, src.data, src.metadata, src.content_type, multipart=len(src.data) >= 8 * 1024 * 1024)

    def complete_multipart_upload(self, Bucket, Key, UploadId, MultipartUpload, IfNoneMatch=None):
        self.calls.append(("complete_multipart_upload", {"Key": Key, "IfNoneMatch": IfNoneMatch}))
        upload = self.uploads.get(UploadId)
        if upload is None:
            raise _error("NoSuchUpload", 404, "CompleteMultipartUpload")
        for p in MultipartUpload["Parts"]:
            etag = upload.get("etags", {}).get(p["PartNumber"])
            if p["PartNumber"] not in upload["parts"] or (etag is not None and etag != p["ETag"]):
                raise _error("InvalidPart", 400, "CompleteMultipartUpload")
        if callable(self.before_publish):
            self.before_publish()
        if IfNoneMatch == "*" and (Bucket, Key) in self.objects:
            raise _error("PreconditionFailed", 412, "CompleteMultipartUpload")
        data = b"".join(upload["parts"][p["PartNumber"]] for p in MultipartUpload["Parts"])
        obj = self.put(Bucket, Key, data, upload["metadata"], upload["ct"], multipart=True)
        del self.uploads[UploadId]
        # What S3 answers: the published version (when versioned) and its ETag.
        resp: dict = {"ETag": obj.etag, "Bucket": Bucket, "Key": Key}
        if obj.version_id:
            resp["VersionId"] = obj.version_id
        return resp

    def abort_multipart_upload(self, Bucket, Key, UploadId):
        self.aborted.append(UploadId)
        self.uploads.pop(UploadId, None)

    def delete_object(self, Bucket, Key, VersionId=None, IfMatch=None):
        """S3's versioned semantics: permanently deleting the current version makes the newest
        noncurrent version current again (readable at the key); deleting a noncurrent version
        removes only it; a delete without a version in a versioned bucket hides the object behind
        a delete marker."""
        self.calls.append(("delete_object", {"Key": Key, "VersionId": VersionId, "IfMatch": IfMatch}))
        if "DeleteObject" in self.denied:
            raise _error("AccessDenied", 403, "DeleteObject")
        if self.fail_deletes:
            self.fail_deletes -= 1
            raise _error("InternalError", 500, "DeleteObject")
        if IfMatch is not None and VersionId is not None:
            # Real S3 refuses a condition on deleting a specific version (checked live 2026-12-05).
            raise _error("NotImplemented", 501, "DeleteObject")
        obj = self.objects.get((Bucket, Key))
        if VersionId is not None:

            def own(o):
                return o.version_id == VersionId or (VersionId == "null" and o.version_id is None)

            marker = next((m for m in self.markers if m == (Bucket, Key, VersionId)), None)
            if marker is not None:
                # Removing the newest marker makes the newest noncurrent version current again.
                self.markers.remove(marker)
                if obj is None and not any((b, k) == (Bucket, Key) for b, k, _v in self.markers):
                    older = [i for i, (b, k, _o) in enumerate(self.noncurrent) if (b, k) == (Bucket, Key)]
                    if older:
                        self.objects[(Bucket, Key)] = self.noncurrent.pop(older[-1])[2]
            elif obj is not None and own(obj):
                del self.objects[(Bucket, Key)]
                older = [i for i, (b, k, _o) in enumerate(self.noncurrent) if (b, k) == (Bucket, Key)]
                if older:
                    self.objects[(Bucket, Key)] = self.noncurrent.pop(older[-1])[2]
            else:
                self.noncurrent = [(b, k, o) for b, k, o in self.noncurrent if not ((b, k) == (Bucket, Key) and own(o))]
            return {}
        if obj is None:
            if IfMatch is not None:
                # A condition needs a current object: a delete marker answers 412, a key never written 404.
                if any((b, k) == (Bucket, Key) for b, k, _v in self.markers):
                    raise _error("PreconditionFailed", 412, "DeleteObject")
                raise _error("NoSuchKey", 404, "DeleteObject")
            return {}
        if IfMatch is not None and IfMatch != obj.etag:
            raise _error("PreconditionFailed", 412, "DeleteObject")
        if self.versioning:
            self.noncurrent.append((Bucket, Key, obj))
            self.markers.append((Bucket, Key, f"v{next(_ids)}"))
        del self.objects[(Bucket, Key)]
        if self.lose_delete_replies:
            from botocore.exceptions import ReadTimeoutError

            self.lose_delete_replies -= 1
            raise ReadTimeoutError(endpoint_url=f"https://{Bucket}.s3.amazonaws.com/{Key}")
        return {}

    def list_object_versions(
        self,
        Bucket,
        Prefix="",
        MaxKeys=1000,
        KeyMarker=None,
        VersionIdMarker=None,
        ExpectedBucketOwner=None,
        **_kw,
    ):
        """Every version and delete marker, by key then newest first, paged by key/version marker."""
        self.calls.append(("list_object_versions", {"KeyMarker": KeyMarker, "VersionIdMarker": VersionIdMarker}))
        self._check_owner(Bucket, ExpectedBucketOwner, "ListObjectVersions")
        if self.list_error:
            raise _error(self.list_error, 403 if self.list_error == "AccessDenied" else 500, "ListObjectVersions")
        rows: list[tuple[str, int, dict, bool]] = []

        def seq(version_id):
            return int(version_id[1:]) if version_id and version_id != "null" else 0

        for (b, k), o in self.objects.items():
            if b == Bucket and k.startswith(Prefix):
                rows.append(
                    (
                        k,
                        seq(o.version_id),
                        {
                            "Key": k,
                            "VersionId": o.version_id or "null",
                            "Size": len(o.data),
                            "ETag": o.etag,
                            "LastModified": o.last_modified,
                        },
                        False,
                    )
                )
        for b, k, o in self.noncurrent:
            if b == Bucket and k.startswith(Prefix):
                rows.append(
                    (
                        k,
                        seq(o.version_id),
                        {
                            "Key": k,
                            "VersionId": o.version_id or "null",
                            "Size": len(o.data),
                            "ETag": o.etag,
                            "LastModified": o.last_modified,
                        },
                        False,
                    )
                )
        for b, k, v in self.markers:
            if b == Bucket and k.startswith(Prefix):
                rows.append((k, seq(v), {"Key": k, "VersionId": v}, True))
        rows.sort(key=lambda r: (r[0], -r[1]))
        newest = {}
        for k, n, _e, _m in rows:
            newest.setdefault(k, n)
        start = 0
        if KeyMarker is not None:
            for i, (k, _n, e, _m) in enumerate(rows):
                if k == KeyMarker and e["VersionId"] == VersionIdMarker:
                    start = i + 1
                    break
            else:
                start = next((i for i, r in enumerate(rows) if r[0] > KeyMarker), len(rows))
        page = rows[start : start + MaxKeys]
        resp: dict = {"Versions": [], "DeleteMarkers": [], "IsTruncated": start + MaxKeys < len(rows)}
        for k, n, e, is_marker in page:
            (resp["DeleteMarkers"] if is_marker else resp["Versions"]).append({**e, "IsLatest": newest[k] == n})
        if resp["IsTruncated"]:
            resp["NextKeyMarker"], resp["NextVersionIdMarker"] = page[-1][0], page[-1][2]["VersionId"]
        return resp

    def delete_objects(self, Bucket, Delete, ExpectedBucketOwner=None):
        """Per-item results like S3: Deleted entries and Errors with a code; absent versions succeed."""
        self.calls.append(("delete_objects", {"Objects": list(Delete["Objects"])}))
        self._check_owner(Bucket, ExpectedBucketOwner, "DeleteObjects")
        if self.batch_error:
            raise _error(self.batch_error, 403 if self.batch_error == "AccessDenied" else 500, "DeleteObjects")
        deleted, errors = [], []
        for item in Delete["Objects"]:
            key, version = item["Key"], item.get("VersionId")
            code = self.item_errors.get((key, version))
            if code:
                errors.append({"Key": key, "VersionId": version, "Code": code, "Message": "refused"})
                continue
            if "ETag" in item and version is not None:
                # Real S3 (general purpose buckets, checked live 2026-12-05): a condition on deleting a
                # specific version, the null version included, is not implemented.
                errors.append({"Key": key, "VersionId": version, "Code": "NotImplemented", "Message": "condition"})
                continue
            if "ETag" in item:
                # A conditional delete of the current object: only one whose ETag matches is removed.
                target = self._version(Bucket, key, version)
                if target is not None and target.etag != item["ETag"]:
                    errors.append({"Key": key, "VersionId": version, "Code": "PreconditionFailed", "Message": "etag"})
                    continue
            self.delete_object(Bucket=Bucket, Key=key, VersionId=version)
            deleted.append({"Key": key, "VersionId": version})
        return {"Deleted": deleted, "Errors": errors}
