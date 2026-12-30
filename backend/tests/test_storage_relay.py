"""Resumable relay uploads on each store (step 11, stage 6): only progress the store confirms is kept."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.storage.relay import RelayStateInvalid, open_gcs_relay, open_s3_relay


@pytest.mark.asyncio
async def test_s3_resumes_only_the_leading_parts_s3_confirms_with_the_same_etag():
    client = MagicMock()
    client.list_parts.return_value = {"Parts": [{"PartNumber": 1, "ETag": "e1"}, {"PartNumber": 2, "ETag": "other"}]}
    resume = {
        "uri": "s3://b/k",
        "size": 30,
        "offset": 20,
        "upload_id": "u1",
        "parts": [{"number": 1, "etag": "e1", "size": 10}, {"number": 2, "etag": "e2", "size": 10}],
    }
    with patch("app.adapters.storage.relay._s3_part_bytes", return_value=10):
        relay = await open_s3_relay(client, "b", "k", "s3://b/k", 30, resume)
    assert relay.offset == 10 and [p["number"] for p in relay.parts] == [1]
    client.upload_part.return_value = {"ETag": "e2b"}
    await relay.write(b"x" * 10)
    await relay.write(b"y" * 10)
    assert [c.kwargs["PartNumber"] for c in client.upload_part.call_args_list] == [2, 3]
    client.complete_multipart_upload.return_value = {"VersionId": "v9"}
    identity = await relay.finish()
    assert identity.version == "versionid:v9"
    parts = client.complete_multipart_upload.call_args.kwargs["MultipartUpload"]["Parts"]
    assert [p["PartNumber"] for p in parts] == [1, 2, 3]


@pytest.mark.asyncio
async def test_a_relay_state_for_another_object_or_size_is_never_resumed():
    with pytest.raises(RelayStateInvalid):
        await open_s3_relay(
            MagicMock(), "b", "k", "s3://b/k", 30, {"uri": "s3://b/other", "size": 30, "upload_id": "u"}
        )
    store = MagicMock()
    with pytest.raises(RelayStateInvalid):
        await open_gcs_relay(store, "gs://b/k", 30, {"uri": "gs://b/k", "size": 31, "session": "https://s"})


@pytest.mark.asyncio
async def test_gcs_resumes_at_the_offset_the_session_reports_and_sends_content_ranges():
    from app.adapters.storage.relay import GcsRelayUpload

    store = MagicMock()
    sent = []

    def put(self, data, content_range):
        sent.append(content_range)
        if content_range == "bytes */30":
            return 308, {"Range": "bytes=0-9"}
        return 200, {}

    with patch.object(GcsRelayUpload, "_put", put):
        relay = await open_gcs_relay(store, "gs://b/k", 30, {"uri": "gs://b/k", "size": 30, "session": "https://s"})
        assert relay.offset == 10
        await relay.write(b"x" * 20)
    assert sent == ["bytes */30", "bytes 10-29/30"]
    assert "session" in relay.state()


@pytest.mark.asyncio
async def test_gcs_keeps_only_the_bytes_a_partial_acknowledgement_confirms():
    from app.adapters.storage.relay import GcsRelayUpload

    answers = iter([(308, {"Range": "bytes=0-14"}), (308, {}), (308, {"Range": "bytes=0-14"})])
    with patch.object(GcsRelayUpload, "_put", lambda self, data, rng: next(answers)):
        relay = await open_gcs_relay(MagicMock(create_resumable_upload_url=_url), "gs://b/k", 40, None)
        await relay.write(b"x" * 20)
        assert relay.offset == 15  # the session kept 15 of the 20 bytes: the rest is sent again
        await relay.write(b"y" * 20)  # no Range at all: the confirmed offset is asked for
        assert relay.offset == 15


async def _url(uri, size_bytes, create_only=False):
    assert create_only  # a relay session can only create its object, never replace one
    return "https://session"


@pytest.mark.asyncio
async def test_s3_resume_reads_every_page_of_confirmed_parts():
    client = MagicMock()
    pages = {
        None: {"Parts": [{"PartNumber": 1, "ETag": "e1"}], "IsTruncated": True, "NextPartNumberMarker": 1},
        1: {"Parts": [{"PartNumber": 2, "ETag": "e2"}], "IsTruncated": False},
    }
    client.list_parts.side_effect = lambda **kw: pages[kw.get("PartNumberMarker")]
    resume = {
        "uri": "s3://b/k",
        "size": 30,
        "offset": 20,
        "upload_id": "u1",
        "parts": [{"number": 1, "etag": "e1", "size": 10}, {"number": 2, "etag": "e2", "size": 10}],
    }
    relay = await open_s3_relay(client, "b", "k", "s3://b/k", 30, resume)
    assert relay.offset == 20 and [p["number"] for p in relay.parts] == [1, 2]


@pytest.mark.asyncio
async def test_s3_relay_parts_are_sized_by_the_shared_multipart_rule():
    from app.adapters.storage.s3 import multipart_part_size

    client = MagicMock()
    client.create_multipart_upload.return_value = {"UploadId": "u"}
    size = 200 * 1024**3  # 200 GiB: more than 10,000 parts of 8 MiB
    relay = await open_s3_relay(client, "b", "k", "s3://b/k", size, None)
    assert relay.part_bytes == multipart_part_size(size)
    assert -(-size // relay.part_bytes) <= 10_000


@pytest.mark.asyncio
async def test_s3_finish_settles_a_completion_whose_reply_was_lost():
    from botocore.exceptions import ClientError

    client = MagicMock()
    client.create_multipart_upload.return_value = {"UploadId": "u"}
    client.upload_part.return_value = {"ETag": "e1"}
    relay = await open_s3_relay(client, "b", "k", "s3://b/k", 10, None)
    await relay.write(b"x" * 10)
    client.complete_multipart_upload.side_effect = ClientError(
        {"Error": {"Code": "NoSuchUpload"}}, "CompleteMultipartUpload"
    )
    client.head_object.return_value = {"ContentLength": 10, "VersionId": "v3"}
    identity = await relay.finish()
    assert identity.version == "versionid:v3" and identity.size_bytes == 10


@pytest.mark.asyncio
async def test_s3_finish_never_settles_on_an_object_of_another_size():
    from botocore.exceptions import ClientError

    client = MagicMock()
    client.create_multipart_upload.return_value = {"UploadId": "u"}
    client.upload_part.return_value = {"ETag": "e1"}
    relay = await open_s3_relay(client, "b", "k", "s3://b/k", 10, None)
    await relay.write(b"x" * 10)
    client.complete_multipart_upload.side_effect = ClientError(
        {"Error": {"Code": "NoSuchUpload"}}, "CompleteMultipartUpload"
    )
    client.head_object.return_value = {"ContentLength": 7, "VersionId": "v3"}
    with pytest.raises(RelayStateInvalid):
        await relay.finish()


# -- Review round 2: settle before resuming, bounded buffers, the earlier writer ended -------------------


@pytest.mark.asyncio
async def test_s3_resume_after_a_lost_completion_settles_from_the_completed_object():
    from botocore.exceptions import ClientError

    client = MagicMock()
    client.list_parts.side_effect = ClientError({"Error": {"Code": "NoSuchUpload"}}, "ListParts")
    client.head_object.return_value = {"ContentLength": 20, "VersionId": "v7"}
    resume = {
        "uri": "s3://b/k",
        "size": 20,
        "offset": 20,
        "upload_id": "u1",
        "parts": [{"number": 1, "etag": "e1", "size": 20}],
    }
    relay = await open_s3_relay(client, "b", "k", "s3://b/k", 20, resume)
    assert relay.offset == 20
    identity = await relay.finish()
    assert identity.version == "versionid:v7"
    client.complete_multipart_upload.assert_not_called()
    client.create_multipart_upload.assert_not_called()


@pytest.mark.asyncio
async def test_s3_resume_of_an_ended_upload_without_its_object_is_invalid():
    from botocore.exceptions import ClientError

    client = MagicMock()
    client.list_parts.side_effect = ClientError({"Error": {"Code": "NoSuchUpload"}}, "ListParts")
    client.head_object.side_effect = ClientError({"Error": {"Code": "404"}}, "HeadObject")
    resume = {"uri": "s3://b/k", "size": 20, "offset": 10, "upload_id": "u1", "parts": []}
    with pytest.raises(RelayStateInvalid):
        await open_s3_relay(client, "b", "k", "s3://b/k", 20, resume)


@pytest.mark.asyncio
async def test_a_huge_s3_relay_reads_at_most_the_relay_buffer_and_spools_each_part():
    from app.adapters.storage import relay as relay_module

    client = MagicMock()
    client.create_multipart_upload.return_value = {"UploadId": "u"}
    size = 500 * 1024**3
    big = await open_s3_relay(client, "b", "k", "s3://b/k", size, None)
    assert big.chunk_bytes <= relay_module.RELAY_CHUNK_BYTES  # 8 MiB in memory, whatever the part size

    bodies: list[bytes] = []

    def upload_part(**kw):
        bodies.append(kw["Body"].read())
        return {"ETag": f"e{len(bodies)}"}

    client.upload_part.side_effect = upload_part
    with (
        patch.object(relay_module, "_s3_part_bytes", return_value=10),
        patch.object(relay_module, "RELAY_CHUNK_BYTES", 4),
    ):
        small = await open_s3_relay(client, "b", "k2", "s3://b/k2", 14, None)
        while small.position < 14:
            await small.write(b"z" * small.next_length)
    assert bodies == [b"z" * 10, b"z" * 4]
    assert small.offset == 14


@pytest.mark.asyncio
async def test_abandoning_a_relay_ends_its_earlier_writer_on_each_store():
    from app.adapters.storage.relay import GcsRelayUpload, abandon_gcs_relay, abandon_s3_relay

    client = MagicMock()
    await abandon_s3_relay(client, "b", "k", {"uri": "s3://b/k", "upload_id": "u1"})
    client.abort_multipart_upload.assert_called_once_with(Bucket="b", Key="k", UploadId="u1")

    deleted: list[str] = []

    def delete(self):
        deleted.append(self.session_url)
        return 499

    with patch.object(GcsRelayUpload, "_delete", delete):
        await abandon_gcs_relay({"uri": "gs://b/k", "size": 3, "session": "https://s"})
    assert deleted == ["https://s"]


@pytest.mark.asyncio
async def test_s3_relay_completion_is_create_only_and_refuses_an_occupied_key():
    from botocore.exceptions import ClientError

    client = MagicMock()
    client.create_multipart_upload.return_value = {"UploadId": "u"}
    client.upload_part.return_value = {"ETag": "e1"}
    relay = await open_s3_relay(client, "b", "k", "s3://b/k", 10, None)
    await relay.write(b"x" * 10)
    client.complete_multipart_upload.side_effect = ClientError(
        {"Error": {"Code": "PreconditionFailed"}}, "CompleteMultipartUpload"
    )
    with pytest.raises(RelayStateInvalid):
        await relay.finish()
    assert client.complete_multipart_upload.call_args.kwargs["IfNoneMatch"] == "*"


@pytest.mark.asyncio
async def test_s3_ends_every_unfinished_upload_under_a_prefix_only():
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode

    store = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    client = MagicMock()
    client.get_paginator.return_value.paginate.return_value = [
        {"Uploads": [{"Key": "work-node-saves/7/op/a.bin", "UploadId": "u1"}]},
        {"Uploads": [{"Key": "work-node-saves/7/op/b.bin", "UploadId": "u2"}]},
    ]
    with (
        patch.object(store, "_get_credentials", AsyncMock(return_value=None)),
        patch.object(store, "_get_s3_client", return_value=client),
    ):
        ended = await store.abort_incomplete_uploads("s3://w/work-node-saves/7/")
    assert ended == 2
    assert client.get_paginator.return_value.paginate.call_args.kwargs == {
        "Bucket": "w",
        "Prefix": "work-node-saves/7/",
    }


@pytest.mark.asyncio
async def test_each_store_signs_a_read_of_exactly_one_version():
    """Review round 6: a File download is pinned to its registered version, never the name."""
    from app.adapters.models import ObjectIdentity
    from app.adapters.storage.gcs import GcsStorageProvider
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode

    s3 = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    client = MagicMock()
    client.get_bucket_versioning.return_value = {"Status": "Enabled"}
    client.generate_presigned_url.return_value = "https://signed"
    with (
        patch.object(s3, "_get_credentials", AsyncMock(return_value=None)),
        patch.object(s3, "_get_s3_client", return_value=client),
    ):
        await s3.sign_version_read(ObjectIdentity(uri="s3://b/k", size_bytes=1, version="versionid:v9"))
        assert client.generate_presigned_url.call_args.kwargs["Params"]["VersionId"] == "v9"
        # Round 8 item 15: an ETag identity is signed as the current immutable version carrying that ETag.
        client.head_object.return_value = {"VersionId": "v7", "ETag": '"x"'}
        await s3.sign_version_read(ObjectIdentity(uri="s3://b/k", size_bytes=1, version="etag:x"))
        assert client.head_object.call_args.kwargs["IfMatch"] == "x"
        assert client.generate_presigned_url.call_args.kwargs["Params"]["VersionId"] == "v7"
        # No immutable version (an unversioned bucket), or another ETag: never signed by name.
        client.get_bucket_versioning.return_value = {}
        for head in ({"VersionId": "null", "ETag": '"x"'}, {"ETag": '"x"'}, {"VersionId": "v8", "ETag": '"y"'}):
            client.head_object.return_value = head
            with pytest.raises(ValueError):
                await s3.sign_version_read(ObjectIdentity(uri="s3://b/k", size_bytes=1, version="etag:x"))

    gcs = GcsStorageProvider(mode=ComputeMode.KUBERNETES)
    bucket = MagicMock()
    gclient = MagicMock(bucket=MagicMock(return_value=bucket))
    with (
        patch.object(gcs, "_get_credentials", AsyncMock(return_value=None)),
        patch.object(gcs, "_get_gcs_client", return_value=gclient),
    ):
        await gcs.sign_version_read(ObjectIdentity(uri="gs://b/k", size_bytes=1, version="generation:42"))
    assert bucket.blob.call_args.kwargs["generation"] == 42
    assert bucket.blob.return_value.generate_signed_url.call_args.kwargs["generation"] == 42


@pytest.mark.asyncio
async def test_s3_compares_a_recorded_etag_or_version_id_with_the_current_object():
    """Round 9 item 13: an unchanged S3 object recorded by ETag is current even though it now reports a
    version ID (the store compares its own version forms); a replaced one is not."""
    from unittest.mock import AsyncMock, MagicMock

    from app.adapters.models import ObjectIdentity
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode

    s3 = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    client = MagicMock()
    client.head_object.return_value = {"VersionId": "v7", "ETag": '"x"'}
    with (
        patch.object(s3, "_get_credentials", AsyncMock(return_value=None)),
        patch.object(s3, "_get_s3_client", return_value=client),
    ):
        assert await s3.is_current_version(ObjectIdentity(uri="s3://b/k", size_bytes=1, version="etag:x"))
        assert await s3.is_current_version(ObjectIdentity(uri="s3://b/k", size_bytes=1, version="versionid:v7"))
        assert not await s3.is_current_version(ObjectIdentity(uri="s3://b/k", size_bytes=1, version="etag:y"))
        assert not await s3.is_current_version(ObjectIdentity(uri="s3://b/k", size_bytes=1, version="versionid:v6"))


@pytest.mark.asyncio
async def test_s3_pins_an_object_written_before_versioning_while_its_bucket_versions():
    """Round 10 item 8: an object from before versioning was enabled is S3's `null` version, immutable while
    the bucket versions: an unchanged one recorded by ETag downloads pinned to it. A bucket that does not
    version (never enabled, or suspended) still has nothing immutable to sign: refused, never by name."""
    from unittest.mock import AsyncMock, MagicMock

    from app.adapters.models import ObjectIdentity
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode

    s3 = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    client = MagicMock()
    client.head_object.return_value = {"VersionId": "null", "ETag": '"x"'}
    client.generate_presigned_url.return_value = "https://signed"
    identity = ObjectIdentity(uri="s3://b/k", size_bytes=1, version="etag:x")
    with (
        patch.object(s3, "_get_credentials", AsyncMock(return_value=None)),
        patch.object(s3, "_get_s3_client", return_value=client),
    ):
        client.get_bucket_versioning.return_value = {"Status": "Enabled"}
        await s3.sign_version_read(identity)
        assert client.generate_presigned_url.call_args.kwargs["Params"]["VersionId"] == "null"
        for status in ({"Status": "Suspended"}, {}):
            client.get_bucket_versioning.return_value = status
            with pytest.raises(ValueError):
                await s3.sign_version_read(identity)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("failure", ["unavailable", "denied", "missing"])
async def test_storage_reads_for_serving_raise_only_normalized_errors(cloud, failure):
    """Round 12 item 8: provider SDK errors never escape the storage BAL's serving reads: each maps to the
    BAL's own normalized error."""
    from unittest.mock import AsyncMock, MagicMock

    from botocore.exceptions import ClientError
    from google.api_core.exceptions import Forbidden, NotFound, ServiceUnavailable

    from app.adapters.models import ObjectIdentity, StorageAccessDenied, StorageObjectNotFound, StorageUnavailable
    from app.adapters.storage.gcs import GcsStorageProvider
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode

    def s3_error(code, status):
        return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "HeadObject")

    raised = {
        ("aws", "unavailable"): s3_error("ServiceUnavailable", 503),
        ("aws", "denied"): s3_error("AccessDenied", 403),
        ("aws", "missing"): s3_error("404", 404),
        ("gcp", "unavailable"): ServiceUnavailable("down"),
        ("gcp", "denied"): Forbidden("no"),
        ("gcp", "missing"): NotFound("gone"),
    }[(cloud, failure)]
    expected = {"unavailable": StorageUnavailable, "denied": StorageAccessDenied, "missing": StorageObjectNotFound}[
        failure
    ]
    uri = "s3://bioaf-raw/k" if cloud == "aws" else "gs://bioaf-raw/k"
    version = "versionid:v1" if cloud == "aws" else "generation:1"
    store = (S3StorageProvider if cloud == "aws" else GcsStorageProvider)(mode=ComputeMode.KUBERNETES)
    with (
        patch.object(store, "_get_credentials", AsyncMock(return_value=None)),
        patch.object(store, "object_identity", AsyncMock(side_effect=raised)),
    ):
        if cloud == "aws":
            client = MagicMock()
            client.head_object.side_effect = raised
            with patch.object(store, "_get_s3_client", return_value=client), pytest.raises(expected):
                await store.is_current_version(ObjectIdentity(uri=uri, size_bytes=1, version=version))
        else:
            with pytest.raises(expected):
                await store.is_current_version(ObjectIdentity(uri=uri, size_bytes=1, version=version))
        with pytest.raises(expected):
            await store.current_identity(uri)


@pytest.mark.asyncio
async def test_an_etag_recorded_s3_input_is_staged_as_its_version_or_refused():
    """Round 12 item 9: one BAL decision (``pinned_identity``) for download and staging: an ETag-recorded
    object stages as its immutable version ID while the bucket versions; a suspended or never-versioned
    bucket refuses (the documented support decision)."""
    from unittest.mock import AsyncMock, MagicMock

    from app.adapters.models import ObjectIdentity, UnpinnableVersion
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode

    s3 = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    client = MagicMock()
    identity = ObjectIdentity(uri="s3://bioaf-raw/k", size_bytes=1, version="etag:x")
    with (
        patch.object(s3, "_get_credentials", AsyncMock(return_value=None)),
        patch.object(s3, "_get_s3_client", return_value=client),
    ):
        client.head_object.return_value = {"VersionId": "v7", "ETag": '"x"'}
        client.get_bucket_versioning.return_value = {"Status": "Enabled"}
        assert (await s3.pinned_identity(identity)).version == "versionid:v7"
        client.head_object.return_value = {"VersionId": "null", "ETag": '"x"'}
        for status in ({"Status": "Suspended"}, {}):
            client.get_bucket_versioning.return_value = status
            with pytest.raises(UnpinnableVersion):
                await s3.pinned_identity(identity)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["etag:x", "versionid:v7"])
async def test_s3_pinning_refuses_every_bucket_that_is_not_versioning_enabled(version):
    """Round 13 item 7: a bucket that does not version (suspended, or never enabled) is unsupported storage
    for every pin, not only the null version: an ETag that resolves to an older real version ID left over
    from before a suspension is refused too."""
    from unittest.mock import AsyncMock, MagicMock

    from app.adapters.models import ObjectIdentity, UnpinnableVersion
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode

    s3 = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    client = MagicMock()
    client.head_object.return_value = {"VersionId": "v7", "ETag": '"x"'}
    identity = ObjectIdentity(uri="s3://bioaf-raw/k", size_bytes=1, version=version)
    with (
        patch.object(s3, "_get_credentials", AsyncMock(return_value=None)),
        patch.object(s3, "_get_s3_client", return_value=client),
    ):
        client.get_bucket_versioning.return_value = {"Status": "Enabled"}
        assert (await s3.pinned_identity(identity)).version == "versionid:v7"
        for status in ({"Status": "Suspended"}, {}):
            client.get_bucket_versioning.return_value = status
            with pytest.raises(UnpinnableVersion):
                await s3.pinned_identity(identity)


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["head_object", "get_bucket_versioning"])
@pytest.mark.parametrize("failure", ["unavailable", "denied", "missing", "network"])
async def test_s3_pinning_raises_only_normalized_errors(call, failure):
    """Round 13 item 7: the pin's HeadObject and GetBucketVersioning reads map SDK errors to the BAL's own
    normalized errors, like every other serving read."""
    from unittest.mock import AsyncMock, MagicMock

    from botocore.exceptions import ClientError, EndpointConnectionError

    from app.adapters.models import ObjectIdentity, StorageAccessDenied, StorageObjectNotFound, StorageUnavailable
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode

    def s3_error(code, status):
        return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "Op")

    raised = {
        "unavailable": s3_error("ServiceUnavailable", 503),
        "denied": s3_error("AccessDenied", 403),
        "missing": s3_error("NoSuchBucket", 404),
        "network": EndpointConnectionError(endpoint_url="https://s3"),
    }[failure]
    expected = {
        "unavailable": StorageUnavailable,
        "denied": StorageAccessDenied,
        "missing": StorageObjectNotFound,
        "network": StorageUnavailable,
    }[failure]
    s3 = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    client = MagicMock()
    client.head_object.return_value = {"VersionId": "v7", "ETag": '"x"'}
    client.get_bucket_versioning.return_value = {"Status": "Enabled"}
    getattr(client, call).side_effect = raised
    with (
        patch.object(s3, "_get_credentials", AsyncMock(return_value=None)),
        patch.object(s3, "_get_s3_client", return_value=client),
        pytest.raises(expected),
    ):
        await s3.pinned_identity(ObjectIdentity(uri="s3://bioaf-raw/k", size_bytes=1, version="etag:x"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"Status": "Enabled"}, None),
        ({"Status": "Suspended"}, "UnpinnableVersion"),
        ({}, "UnpinnableVersion"),
        ("denied", "StorageAccessDenied"),
        ("unavailable", "StorageUnavailable"),
    ],
)
async def test_s3_storage_keeps_versions_only_while_its_bucket_versioning_is_enabled(answer, expected):
    """Round 14 item 7: the BAL's one check of the documented support decision, with normalized errors."""
    from unittest.mock import AsyncMock, MagicMock

    from botocore.exceptions import ClientError

    from app.adapters import models
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode

    s3 = S3StorageProvider(mode=ComputeMode.KUBERNETES)
    client = MagicMock()
    if answer == "denied":
        client.get_bucket_versioning.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied"}, "ResponseMetadata": {"HTTPStatusCode": 403}}, "GetBucketVersioning"
        )
    elif answer == "unavailable":
        client.get_bucket_versioning.side_effect = ClientError(
            {"Error": {"Code": "ServiceUnavailable"}, "ResponseMetadata": {"HTTPStatusCode": 503}},
            "GetBucketVersioning",
        )
    else:
        client.get_bucket_versioning.return_value = answer
    with (
        patch.object(s3, "_get_credentials", AsyncMock(return_value=None)),
        patch.object(s3, "_get_s3_client", return_value=client),
    ):
        if expected is None:
            await s3.require_kept_versions("s3://bioaf-raw/k")
        else:
            with pytest.raises(getattr(models, expected)):
                await s3.require_kept_versions("s3://bioaf-raw/k")
