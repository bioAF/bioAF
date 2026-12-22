"""Resumable relay uploads on each store (step 11, stage 6): only progress the store confirms is kept."""

from unittest.mock import MagicMock, patch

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


async def _url(uri, size_bytes):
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
    assert relay.chunk_bytes == multipart_part_size(size)
    assert -(-size // relay.chunk_bytes) <= 10_000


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
