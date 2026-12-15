"""Bounded reads and create-only saves of retained diagnostic text, through the real adapters.

Retained logs, reports, traces and Custom Pipeline artifacts are read through one bounded reader
that tells the caller what it found: text, an empty object, nothing, a refusal, an over-limit
object or undecodable bytes. A save never replaces an object: an occupied destination holding
exactly the intended bytes is the same save (a lost reply or a repeated pass), anything else is a
conflict and the other object is preserved.
"""

from __future__ import annotations

import pytest

from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.retained_text import (
    RetainedOutcome,
    SaveOutcome,
    read_retained_text,
    save_retained_text,
)
from app.adapters.storage.s3 import S3StorageProvider
from app.settings_contract import ComputeMode
from tests.support.fake_gcs import FakeClient, FakeGcs
from tests.support.fake_s3 import FakeS3

pytestmark = pytest.mark.asyncio

BUCKET = "bioaf-raw-test"
KEY = "nextflow-traces/bioaf-pipeline-7-1765700000/pipeline.log"


def _s3(mode_adapter_factory, monkeypatch):
    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"
    fake = FakeS3(versioning=True)

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None, **_: fake)
    return adapter, fake


def _gcs(mode_adapter_factory, monkeypatch):
    adapter = mode_adapter_factory(GcsStorageProvider, mode=ComputeMode.KUBERNETES)
    fake = FakeGcs(versioning=True)

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_gcs_client", lambda credentials=None: FakeClient(fake))
    return adapter, fake


@pytest.fixture(params=["s3", "gcs"])
def cloud(request, mode_adapter_factory, monkeypatch):
    return (_s3 if request.param == "s3" else _gcs)(mode_adapter_factory, monkeypatch)


def _put(fake, data: bytes) -> None:
    fake.put(BUCKET, KEY, data)


def _uri(adapter) -> str:
    return adapter.build_uri(BUCKET, KEY)


async def test_reads_text_with_line_breaks_intact(cloud):
    adapter, fake = cloud
    _put(fake, b"line one\r\nline two\n\xc3\xa9\n")
    result = await read_retained_text(adapter, _uri(adapter), max_bytes=1024)
    assert result.outcome is RetainedOutcome.FOUND
    assert result.text == "line one\r\nline two\né\n"
    assert result.size == 22


async def test_an_empty_object_is_empty_not_absent(cloud):
    adapter, fake = cloud
    _put(fake, b"")
    result = await read_retained_text(adapter, _uri(adapter), max_bytes=1024)
    assert (result.outcome, result.text) == (RetainedOutcome.EMPTY, "")


async def test_a_missing_object_is_absent(cloud):
    adapter, _ = cloud
    result = await read_retained_text(adapter, _uri(adapter), max_bytes=1024)
    assert (result.outcome, result.text) == (RetainedOutcome.ABSENT, None)


async def test_a_refused_read_is_denied_not_absent(cloud):
    adapter, fake = cloud
    _put(fake, b"secret")
    fake.denied.add("GetObject" if isinstance(fake, FakeS3) else "read")
    result = await read_retained_text(adapter, _uri(adapter), max_bytes=1024)
    assert (result.outcome, result.text) == (RetainedOutcome.DENIED, None)


@pytest.mark.parametrize(
    "size,outcome", [(99, RetainedOutcome.FOUND), (100, RetainedOutcome.FOUND), (101, RetainedOutcome.OVER_LIMIT)]
)
async def test_the_limit_is_inclusive_and_nothing_partial_is_returned(cloud, size, outcome):
    adapter, fake = cloud
    _put(fake, b"x" * size)
    result = await read_retained_text(adapter, _uri(adapter), max_bytes=100)
    assert result.outcome is outcome
    assert result.text == ("x" * size if outcome is RetainedOutcome.FOUND else None)


async def test_strict_decoding_reports_undecodable_bytes_as_malformed(cloud):
    adapter, fake = cloud
    _put(fake, b"task_id\tstatus\n\xff\xfe\n")
    strict = await read_retained_text(adapter, _uri(adapter), max_bytes=1024, strict=True)
    assert (strict.outcome, strict.text) == (RetainedOutcome.MALFORMED, None)
    lenient = await read_retained_text(adapter, _uri(adapter), max_bytes=1024)
    assert lenient.outcome is RetainedOutcome.FOUND
    assert lenient.text.startswith("task_id\tstatus\n")


async def test_a_provider_failure_is_unavailable(cloud, monkeypatch):
    adapter, _ = cloud

    async def broken(uri, *, max_bytes):
        raise ConnectionError("reset by peer https://signed.example/?X-Amz-Signature=abc")

    monkeypatch.setattr(adapter, "read_current", broken)
    result = await read_retained_text(adapter, _uri(adapter), max_bytes=1024)
    assert (result.outcome, result.text) == (RetainedOutcome.UNAVAILABLE, None)


async def test_a_uri_of_another_scheme_is_refused_without_a_read(cloud, monkeypatch):
    adapter, _ = cloud
    calls = []
    monkeypatch.setattr(adapter, "read_current", lambda *a, **k: calls.append(a))
    for uri in ("/etc/passwd", "file:///etc/passwd", "", None):
        result = await read_retained_text(adapter, uri, max_bytes=1024)
        assert result.outcome is RetainedOutcome.UNAVAILABLE
    assert calls == []


async def test_save_publishes_plain_text_once(cloud):
    adapter, fake = cloud
    outcome = await save_retained_text(adapter, _uri(adapter), b"head pod output\n")
    assert outcome is SaveOutcome.SAVED
    stored = fake.objects[(BUCKET, KEY)]
    assert stored.data == b"head pod output\n"
    assert stored.content_type == "text/plain"


async def test_a_repeated_save_of_the_same_bytes_is_the_same_save(cloud):
    adapter, fake = cloud
    await save_retained_text(adapter, _uri(adapter), b"same bytes")
    outcome = await save_retained_text(adapter, _uri(adapter), b"same bytes")
    assert outcome is SaveOutcome.ALREADY_SAVED
    assert fake.objects[(BUCKET, KEY)].data == b"same bytes"


async def test_a_different_object_at_the_destination_is_preserved_and_reported(cloud):
    adapter, fake = cloud
    _put(fake, b"an older run's log")
    outcome = await save_retained_text(adapter, _uri(adapter), b"this run's log")
    assert outcome is SaveOutcome.CONFLICT
    assert fake.objects[(BUCKET, KEY)].data == b"an older run's log"


async def test_nothing_is_saved_for_empty_text(cloud):
    adapter, fake = cloud
    assert await save_retained_text(adapter, _uri(adapter), b"") is SaveOutcome.NOTHING_TO_SAVE
    assert (BUCKET, KEY) not in fake.objects


async def test_a_lost_reply_after_the_write_applied_reconciles_to_saved(mode_adapter_factory, monkeypatch):
    adapter, fake = _s3(mode_adapter_factory, monkeypatch)
    fake.lose_put_replies = 1
    outcome = await save_retained_text(adapter, _uri(adapter), b"bytes that landed")
    assert outcome is SaveOutcome.ALREADY_SAVED
    assert fake.objects[(BUCKET, KEY)].data == b"bytes that landed"


async def test_a_failed_write_is_unconfirmed(cloud, monkeypatch):
    adapter, fake = cloud

    async def broken(uri, data, *, content_type="application/octet-stream"):
        raise ConnectionError("network down")

    monkeypatch.setattr(adapter, "write_bytes_create_only", broken)
    assert await save_retained_text(adapter, _uri(adapter), b"x") is SaveOutcome.UNCONFIRMED
    assert (BUCKET, KEY) not in fake.objects


async def test_concurrent_captures_of_the_same_log_both_count_as_saved(cloud):
    """Completion and a cancellation racing on one run: one publishes, the other reconciles."""
    import asyncio

    adapter, fake = cloud
    outcomes = await asyncio.gather(
        save_retained_text(adapter, _uri(adapter), b"one head pod log"),
        save_retained_text(adapter, _uri(adapter), b"one head pod log"),
    )
    assert sorted(o.value for o in outcomes) == ["already_saved", "saved"]
    assert all(o.retained for o in outcomes)
    assert fake.objects[(BUCKET, KEY)].data == b"one head pod log"


async def test_a_short_object_body_is_never_found(mode_adapter_factory, monkeypatch):
    """A body that ends before its advertised length is incomplete, not the object."""
    import io

    adapter, fake = _s3(mode_adapter_factory, monkeypatch)
    _put(fake, b"twelve bytes")

    def short_get_object(Bucket, Key, **kw):
        return {"ContentLength": 12, "ETag": '"e"', "Body": io.BytesIO(b"twelv")}

    monkeypatch.setattr(fake, "get_object", short_get_object)
    result = await read_retained_text(adapter, _uri(adapter))
    assert (result.outcome, result.text) == (RetainedOutcome.UNAVAILABLE, None)


async def test_a_short_gcs_download_is_never_found(mode_adapter_factory, monkeypatch):
    adapter, fake = _gcs(mode_adapter_factory, monkeypatch)
    _put(fake, b"twelve bytes")
    from tests.support import fake_gcs

    original = fake_gcs.FakeBlob.download_as_bytes

    def short(self, *a, **kw):
        return original(self, *a, **kw)[:5]

    monkeypatch.setattr(fake_gcs.FakeBlob, "download_as_bytes", short)
    result = await read_retained_text(adapter, _uri(adapter))
    assert (result.outcome, result.text) == (RetainedOutcome.UNAVAILABLE, None)


async def test_a_failed_read_back_after_a_lost_reply_is_unconfirmed(cloud, monkeypatch):
    adapter, fake = cloud

    async def lost(uri, data, *, content_type="application/octet-stream"):
        raise ConnectionError("lost reply")

    async def unreadable(uri, *, max_bytes):
        raise ConnectionError("read back failed")

    monkeypatch.setattr(adapter, "write_bytes_create_only", lost)
    monkeypatch.setattr(adapter, "read_current", unreadable)
    assert await save_retained_text(adapter, _uri(adapter), b"x") is SaveOutcome.UNCONFIRMED


# -- a refused read is reported as refused (follow-up review finding 5) --------------------------


async def test_a_refused_metadata_read_is_denied(cloud, monkeypatch):
    from app.adapters.storage.retained_text import read_retained_object
    from tests.support.fake_s3 import _error

    adapter, fake = cloud
    _put(fake, b"log")
    if isinstance(fake, FakeS3):

        def refused(**kw):
            raise _error("403", 403, "HeadObject")

        monkeypatch.setattr(fake, "head_object", refused)
    else:
        fake.denied.add("read")
    result = await read_retained_object(adapter, _uri(adapter))
    assert result.outcome is RetainedOutcome.DENIED


async def test_a_refused_version_read_is_denied(mode_adapter_factory, monkeypatch):
    from app.adapters.storage.retained_text import read_retained_object

    adapter, fake = _s3(mode_adapter_factory, monkeypatch)
    _put(fake, b"log")
    fake.denied.add("GetObject")
    result = await read_retained_object(adapter, _uri(adapter))
    assert result.outcome is RetainedOutcome.DENIED


async def test_a_refused_body_read_after_inspection_is_denied_on_both_providers(cloud, monkeypatch):
    """Third review, finding 5: the same refusal is the same outcome on GCS and S3."""
    from google.api_core.exceptions import Forbidden

    from app.adapters.storage.retained_text import read_retained_object, read_retained_version
    from tests.support import fake_gcs

    adapter, fake = cloud
    _put(fake, b"log")
    identity = await adapter.object_identity(_uri(adapter))
    if isinstance(fake, FakeS3):
        fake.denied.add("GetObject")
    else:

        def refused(self, *a, **kw):
            raise Forbidden("body read refused")

        monkeypatch.setattr(fake_gcs.FakeBlob, "download_as_bytes", refused)
    assert (await read_retained_object(adapter, _uri(adapter))).outcome is RetainedOutcome.DENIED
    assert (await read_retained_version(adapter, identity)).outcome is RetainedOutcome.DENIED


async def test_an_exact_version_read_reports_changed_and_absent_like_other_reads(cloud):
    from app.adapters.models import ObjectIdentity
    from app.adapters.storage.retained_text import read_retained_version

    adapter, fake = cloud
    _put(fake, b"first")
    identity = await adapter.object_identity(_uri(adapter))
    found = await read_retained_version(adapter, identity)
    assert (found.outcome, found.text) == (RetainedOutcome.FOUND, "first")
    gone = ObjectIdentity(uri=adapter.build_uri(BUCKET, "missing/key"), size_bytes=5, version=identity.version)
    assert (await read_retained_version(adapter, gone)).outcome in (RetainedOutcome.ABSENT, RetainedOutcome.UNAVAILABLE)
