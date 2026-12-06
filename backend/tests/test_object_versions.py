"""Listing and deleting every stored version of every object (versioned storage teardown).

A provider-neutral contract: each entry has the object's URI, an opaque version the adapter alone
interprets, its kind (an object version or an S3 delete marker), its size where known, and whether
it is the current entry for its key. Deletion targets exactly the listed version and reports each
one as deleted (gone, including already absent), refused (retention, lock, permission) or unknown
(a failure whose effect is not known). A denied listing raises; it is never an empty bucket.
"""

from __future__ import annotations

import pytest
from botocore.exceptions import ClientError
from google.api_core.exceptions import Forbidden

from app.adapters.models import ObjectVersion, ObjectVersionKind, VersionDeleteOutcome
from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.settings_contract import ComputeMode
from tests.support.fake_gcs import FakeClient, FakeGcs
from tests.support.fake_s3 import FakeS3


@pytest.fixture
def s3(mode_adapter_factory, monkeypatch):
    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"
    fake = FakeS3(versioning=True)

    async def creds():
        return None

    async def no_recorded_account():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_account_id", no_recorded_account)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None, **_: fake)
    return adapter, fake


@pytest.fixture
def gcs(mode_adapter_factory, monkeypatch):
    adapter = mode_adapter_factory(GcsStorageProvider, mode=ComputeMode.KUBERNETES)
    fake = FakeGcs(versioning=True)

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_gcs_client", lambda credentials=None: FakeClient(fake))
    return adapter, fake


async def _all(adapter, prefix: str, page_size: int = 1000) -> list[ObjectVersion]:
    entries, token = [], None
    while True:
        page = await adapter.list_object_versions(prefix, page_token=token, page_size=page_size)
        entries.extend(page.versions)
        token = page.next_page_token
        if token is None:
            return entries


def _s3_history(fake: FakeS3) -> None:
    """a: two versions (one noncurrent); b: deleted (a delete marker over one version); c: current."""
    fake.put("bk", "a", b"a-old")
    fake.put("bk", "a", b"a-new!")
    fake.put("bk", "b", b"bb")
    fake.delete_object(Bucket="bk", Key="b")
    fake.put("bk", "c", b"c")


@pytest.mark.asyncio
async def test_s3_lists_every_version_and_delete_marker_across_pages(s3):
    adapter, fake = s3
    _s3_history(fake)

    entries = await _all(adapter, "s3://bk/", page_size=2)

    summary = sorted((e.uri, e.kind, e.size_bytes, e.is_latest) for e in entries)
    assert summary == [
        ("s3://bk/a", ObjectVersionKind.OBJECT, 5, False),
        ("s3://bk/a", ObjectVersionKind.OBJECT, 6, True),
        ("s3://bk/b", ObjectVersionKind.DELETE_MARKER, None, True),
        ("s3://bk/b", ObjectVersionKind.OBJECT, 2, False),
        ("s3://bk/c", ObjectVersionKind.OBJECT, 1, True),
    ]
    assert len({e.version for e in entries}) == 5
    assert sum(1 for c, _ in fake.calls if c == "list_object_versions") == 3


@pytest.mark.asyncio
async def test_s3_deleting_every_listed_entry_leaves_nothing(s3):
    adapter, fake = s3
    _s3_history(fake)

    results = await adapter.delete_object_versions(await _all(adapter, "s3://bk/"))

    assert {r.outcome for r in results} == {VersionDeleteOutcome.DELETED}
    assert await _all(adapter, "s3://bk/") == []
    assert not fake.objects and not fake.noncurrent and not fake.markers


@pytest.mark.asyncio
async def test_s3_deleting_a_historical_version_keeps_the_current_object(s3):
    adapter, fake = s3
    _s3_history(fake)
    old = next(e for e in await _all(adapter, "s3://bk/a") if not e.is_latest)

    [result] = await adapter.delete_object_versions([old])

    assert result.outcome is VersionDeleteOutcome.DELETED
    assert fake.objects[("bk", "a")].data == b"a-new!"
    assert [e.is_latest for e in await _all(adapter, "s3://bk/a")] == [True]


@pytest.mark.asyncio
async def test_s3_unversioned_objects_are_the_null_version_and_deletable(s3):
    adapter, fake = s3
    fake.versioning = False
    fake.put("bk", "plain", b"xyz")

    [entry] = await _all(adapter, "s3://bk/")
    assert (entry.kind, entry.is_latest, entry.size_bytes) == (ObjectVersionKind.OBJECT, True, 3)

    [result] = await adapter.delete_object_versions([entry])
    assert result.outcome is VersionDeleteOutcome.DELETED
    assert fake.objects == {}


@pytest.mark.asyncio
async def test_s3_an_already_absent_version_counts_as_deleted(s3):
    adapter, fake = s3
    _s3_history(fake)
    entries = await _all(adapter, "s3://bk/c")
    await adapter.delete_object_versions(entries)

    [again] = await adapter.delete_object_versions(entries)

    assert again.outcome is VersionDeleteOutcome.DELETED


@pytest.mark.asyncio
async def test_s3_per_item_refusals_and_failures_are_reported_and_the_rest_deleted(s3):
    adapter, fake = s3
    _s3_history(fake)
    entries = await _all(adapter, "s3://bk/")
    locked = next(e for e in entries if e.uri.endswith("/a") and not e.is_latest)
    flaky = next(e for e in entries if e.uri.endswith("/c"))
    fake.item_errors[("a", locked.version.removeprefix("versionid:"))] = "AccessDenied"
    fake.item_errors[("c", flaky.version.removeprefix("versionid:"))] = "InternalError"

    results = {r.version.version: r for r in await adapter.delete_object_versions(entries)}

    assert results[locked.version].outcome is VersionDeleteOutcome.REFUSED
    assert results[locked.version].reason == "AccessDenied"
    assert results[flaky.version].outcome is VersionDeleteOutcome.UNKNOWN
    deleted = [v for v, r in results.items() if r.outcome is VersionDeleteOutcome.DELETED]
    assert len(deleted) == 3
    remaining = {e.version for e in await _all(adapter, "s3://bk/")}
    assert remaining == {locked.version, flaky.version}


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "outcome"), [("AccessDenied", "refused"), ("InternalError", "unknown")])
async def test_s3_a_failed_batch_call_reports_every_entry(s3, code, outcome):
    adapter, fake = s3
    _s3_history(fake)
    entries = await _all(adapter, "s3://bk/")
    fake.batch_error = code

    results = await adapter.delete_object_versions(entries)

    assert {r.outcome.value for r in results} == {outcome}
    assert len(results) == len(entries)


@pytest.mark.asyncio
async def test_s3_a_denied_listing_raises_rather_than_reading_as_empty(s3):
    adapter, fake = s3
    _s3_history(fake)
    fake.list_error = "AccessDenied"

    with pytest.raises(ClientError):
        await adapter.list_object_versions("s3://bk/")


@pytest.mark.asyncio
async def test_s3_an_entry_without_a_version_is_refused_never_deleted_untargeted(s3):
    adapter, fake = s3
    fake.put("bk", "a", b"keep")
    entry = ObjectVersion(uri="s3://bk/a", version='etag:"abc"', kind=ObjectVersionKind.OBJECT, is_latest=True)

    [result] = await adapter.delete_object_versions([entry])

    assert result.outcome is VersionDeleteOutcome.REFUSED
    assert fake.objects[("bk", "a")].data == b"keep"
    assert not fake.markers


@pytest.mark.asyncio
async def test_s3_batches_stay_within_the_thousand_entry_limit(s3):
    adapter, fake = s3
    for i in range(1001):
        fake.put("bk", f"k{i:04d}", b"x")

    results = await adapter.delete_object_versions(await _all(adapter, "s3://bk/"))

    assert len(results) == 1001
    batches = [len(kw["Objects"]) for c, kw in fake.calls if c == "delete_objects"]
    assert batches == [1000, 1]


def _gcs_history(fake: FakeGcs) -> None:
    fake.put("bk", "a", b"a-old")
    fake.put("bk", "a", b"a-new!")
    fake.put("bk", "c", b"c")


@pytest.mark.asyncio
async def test_gcs_lists_live_and_noncurrent_generations_across_pages(gcs):
    adapter, fake = gcs
    _gcs_history(fake)

    entries = await _all(adapter, "gs://bk/", page_size=2)

    summary = sorted((e.uri, e.kind, e.size_bytes, e.is_latest) for e in entries)
    assert summary == [
        ("gs://bk/a", ObjectVersionKind.OBJECT, 5, False),
        ("gs://bk/a", ObjectVersionKind.OBJECT, 6, True),
        ("gs://bk/c", ObjectVersionKind.OBJECT, 1, True),
    ]
    assert all(e.version.startswith("generation:") for e in entries)


@pytest.mark.asyncio
async def test_gcs_targeted_deletes_remove_exactly_the_listed_generations(gcs):
    adapter, fake = gcs
    _gcs_history(fake)
    entries = await _all(adapter, "gs://bk/")
    old = next(e for e in entries if not e.is_latest)

    [first] = await adapter.delete_object_versions([old])
    assert first.outcome is VersionDeleteOutcome.DELETED
    assert fake.get("bk", "a").data == b"a-new!"

    rest = await adapter.delete_object_versions(await _all(adapter, "gs://bk/"))
    assert {r.outcome for r in rest} == {VersionDeleteOutcome.DELETED}
    assert await _all(adapter, "gs://bk/") == []
    # Deleting a live generation by number never archives it.
    assert fake.noncurrent == []


@pytest.mark.asyncio
async def test_gcs_retention_refuses_and_a_backend_error_is_unknown(gcs):
    adapter, fake = gcs
    _gcs_history(fake)
    entries = await _all(adapter, "gs://bk/")
    held = next(e for e in entries if not e.is_latest)
    flaky = next(e for e in entries if e.uri.endswith("/c"))
    fake.retained.add(("a", int(held.version.removeprefix("generation:"))))
    fake.failing.add(("c", int(flaky.version.removeprefix("generation:"))))

    results = {r.version.version: r for r in await adapter.delete_object_versions(entries)}

    assert results[held.version].outcome is VersionDeleteOutcome.REFUSED
    assert results[flaky.version].outcome is VersionDeleteOutcome.UNKNOWN
    assert sum(r.outcome is VersionDeleteOutcome.DELETED for r in results.values()) == 1


@pytest.mark.asyncio
async def test_gcs_an_absent_generation_counts_as_deleted(gcs):
    adapter, fake = gcs
    _gcs_history(fake)
    entries = await _all(adapter, "gs://bk/c")
    await adapter.delete_object_versions(entries)

    [again] = await adapter.delete_object_versions(entries)

    assert again.outcome is VersionDeleteOutcome.DELETED


@pytest.mark.asyncio
async def test_gcs_a_denied_listing_raises(gcs):
    adapter, fake = gcs
    fake.list_error = Forbidden("no list")

    with pytest.raises(Forbidden):
        await adapter.list_object_versions("gs://bk/")


@pytest.mark.asyncio
async def test_gcs_an_entry_of_another_provider_is_refused(gcs):
    adapter, fake = gcs
    fake.put("bk", "a", b"keep")
    entry = ObjectVersion(uri="gs://bk/a", version="versionid:xyz", kind=ObjectVersionKind.OBJECT, is_latest=True)

    [result] = await adapter.delete_object_versions([entry])

    assert result.outcome is VersionDeleteOutcome.REFUSED
    assert fake.get("bk", "a").data == b"keep"


@pytest.mark.asyncio
async def test_the_local_store_lists_each_file_as_its_only_version_and_deletes_it(monkeypatch, tmp_path):
    monkeypatch.setenv("BIOAF_COMPUTE_MODE", "local")
    from app.adapters.storage import gcs as gcs_module

    monkeypatch.setattr(gcs_module, "LOCAL_DATA_ROOT", str(tmp_path))
    adapter = GcsStorageProvider()
    uri = adapter.build_uri("bk", "dir/a.txt")
    await adapter.write_bytes(uri, b"abc")

    [entry] = (await adapter.list_object_versions(adapter.build_uri("bk", ""))).versions
    assert (entry.uri, entry.kind, entry.size_bytes, entry.is_latest) == (uri, ObjectVersionKind.OBJECT, 3, True)

    [result] = await adapter.delete_object_versions([entry])
    assert result.outcome is VersionDeleteOutcome.DELETED
    assert not await adapter.exists(uri)


@pytest.mark.asyncio
async def test_gcs_each_targeted_delete_has_a_bounded_time_and_retry_budget(gcs):
    """A slow or throttling provider cannot hold one deletion (and its tracked unit) open indefinitely."""
    from app.adapters.storage.gcs import VERSION_DELETE_RETRY_SECONDS, VERSION_DELETE_TIMEOUT_SECONDS

    adapter, fake = gcs
    _gcs_history(fake)

    await adapter.delete_object_versions(await _all(adapter, "gs://bk/"))

    targeted = [c for c in fake.delete_calls if c["generation"] is not None]
    assert targeted
    assert {c["timeout"] for c in targeted} == {VERSION_DELETE_TIMEOUT_SECONDS}
    assert all(c["retry"] is not None and c["retry"].timeout == VERSION_DELETE_RETRY_SECONDS for c in targeted)
    assert VERSION_DELETE_TIMEOUT_SECONDS <= 30 and VERSION_DELETE_RETRY_SECONDS <= 60


# Versions are listed and deleted only through the version contract above. The earlier
# ``delete(generation=...)`` and ``list_objects(include_versions=True)`` entry points are retired:
# an ordinary delete removes only the live name and can never be pointed at a stored version.


@pytest.mark.asyncio
async def test_s3_ordinary_delete_and_listing_cannot_reach_stored_versions(s3):
    adapter, fake = s3
    fake.put("bk", "k", b"old")
    fake.put("bk", "k", b"new")

    with pytest.raises(TypeError):
        await adapter.delete("s3://bk/k", generation=1)
    with pytest.raises(TypeError):
        await adapter.list_objects("s3://bk/", include_versions=True)

    # Nothing was removed by the refused calls: both versions are still stored.
    assert len(await _all(adapter, "s3://bk/")) == 2


@pytest.mark.asyncio
async def test_gcs_ordinary_delete_and_listing_cannot_reach_stored_versions(gcs):
    adapter, fake = gcs
    _gcs_history(fake)
    before = await _all(adapter, "gs://bk/")

    with pytest.raises(TypeError):
        await adapter.delete("gs://bk/a", generation=1)
    with pytest.raises(TypeError):
        await adapter.list_objects("gs://bk/", include_versions=True)

    assert len(await _all(adapter, "gs://bk/")) == len(before)


@pytest.mark.asyncio
async def test_s3_version_calls_never_reach_a_bucket_another_account_now_owns(s3, monkeypatch):
    """Bucket names are global: a name bioAF confirmed can be deleted and claimed by another account
    between the ownership check and a version call. Each call names the installation's account, so
    S3 refuses it instead of listing or deleting someone else's data."""
    adapter, fake = s3

    async def installation_account():
        return "111111111111"

    monkeypatch.setattr(adapter, "_account_id", installation_account)
    fake.owners["bk"] = "111111111111"
    fake.put("bk", "k", b"ours")
    entries = await _all(adapter, "s3://bk/")
    assert len(entries) == 1

    fake.owners["bk"] = "222222222222"  # replaced under the same name by another account

    with pytest.raises(ClientError):
        await adapter.list_object_versions("s3://bk/")
    results = await adapter.delete_object_versions(entries)
    assert [r.outcome for r in results] == [VersionDeleteOutcome.REFUSED]
    assert ("bk", "k") in fake.objects


def _capture_s3_client_configs(adapter, fake, monkeypatch) -> list:
    """Run the adapter's real client construction, recording the botocore Config of each client."""
    import boto3

    configs: list = []

    def client(service, config=None, **_kw):
        configs.append(config)
        return fake

    monkeypatch.setattr(adapter, "_get_s3_client", S3StorageProvider._get_s3_client.__get__(adapter))
    monkeypatch.setattr(boto3, "client", client)
    return configs


def _attempts_until_failure(client, operation: str, call) -> int:
    """Send a real botocore request whose every attempt S3 answers with 503; count the attempts."""
    from botocore.awsrequest import AWSResponse

    attempts = {"n": 0}

    class Raw:
        def stream(self, **_kw):
            yield b"<Error><Code>SlowDown</Code></Error>"

    def answer_503(request, **_kw):
        attempts["n"] += 1
        return AWSResponse(request.url, 503, {}, Raw())

    client.meta.events.register(f"before-send.s3.{operation}", answer_503)
    with pytest.raises(ClientError):
        call()
    return attempts["n"]


@pytest.mark.asyncio
async def test_s3_version_calls_make_at_most_three_attempts_with_short_timeouts(s3, monkeypatch):
    """A slow or throttling S3 cannot hold one listing page or deletion batch (and the tracked
    deletion unit around it) open for botocore's default 60 s timeouts and repeated retries."""
    import time as time_module

    from app.adapters.storage.s3 import (
        VERSION_CALL_CONNECT_TIMEOUT_SECONDS,
        VERSION_CALL_MAX_ATTEMPTS,
        VERSION_CALL_READ_TIMEOUT_SECONDS,
    )

    adapter, _fake = s3
    monkeypatch.setattr(time_module, "sleep", lambda _s: None)  # retry backoff, not under test
    creds = {"aws_access_key_id": "AKIDEXAMPLE", "aws_secret_access_key": "secret"}
    client = S3StorageProvider._get_s3_client(adapter, creds, bounded=True)

    listing = _attempts_until_failure(client, "ListObjectVersions", lambda: client.list_object_versions(Bucket="bk"))
    batch = _attempts_until_failure(
        client,
        "DeleteObjects",
        lambda: client.delete_objects(Bucket="bk", Delete={"Objects": [{"Key": "k", "VersionId": "v1"}]}),
    )

    assert VERSION_CALL_MAX_ATTEMPTS == 3
    assert listing == batch == 3
    assert client.meta.config.connect_timeout == VERSION_CALL_CONNECT_TIMEOUT_SECONDS == 10
    assert client.meta.config.read_timeout == VERSION_CALL_READ_TIMEOUT_SECONDS == 30


@pytest.mark.asyncio
async def test_s3_ordinary_calls_keep_the_default_transport(s3, monkeypatch):
    """The teardown bounds apply only to version calls; uploads and ordinary reads are unchanged."""
    adapter, fake = s3
    fake.put("bk", "k", b"x")
    configs = _capture_s3_client_configs(adapter, fake, monkeypatch)

    await adapter.delete("s3://bk/k")

    assert len(configs) == 1
    assert configs[0].connect_timeout == 60 and configs[0].read_timeout == 60
    assert configs[0].retries is None


@pytest.mark.asyncio
async def test_gcs_each_version_listing_page_has_a_bounded_time_and_retry_budget(gcs):
    """A slow or throttling GCS cannot hold one listing page open for the client's defaults."""
    from app.adapters.storage.gcs import VERSION_LIST_RETRY_SECONDS, VERSION_LIST_TIMEOUT_SECONDS

    adapter, fake = gcs
    _gcs_history(fake)

    await _all(adapter, "gs://bk/", page_size=1)

    listings = [c for c in fake.list_calls if c["versions"]]
    assert len(listings) >= 3
    assert {c["timeout"] for c in listings} == {VERSION_LIST_TIMEOUT_SECONDS}
    assert all(c["retry"] is not None and c["retry"].timeout == VERSION_LIST_RETRY_SECONDS for c in listings)
    assert VERSION_LIST_TIMEOUT_SECONDS <= 30 and VERSION_LIST_RETRY_SECONDS <= 60


# How long the provider keeps data deleted from a bucket recoverable (GCS soft delete). Destroy
# Storage discloses it rather than implying deleted bytes are erased at once.


@pytest.mark.asyncio
async def test_gcs_reports_the_buckets_soft_delete_retention(gcs):
    adapter, fake = gcs
    fake.soft_delete_seconds["bk"] = 7 * 24 * 3600

    assert await adapter.soft_delete_retention_seconds("gs://bk/") == 7 * 24 * 3600
    assert await adapter.soft_delete_retention_seconds("gs://other/") == 0


@pytest.mark.asyncio
async def test_gcs_an_unreadable_soft_delete_policy_raises_rather_than_reading_as_none(gcs):
    adapter, fake = gcs
    fake.bucket_read_error = Forbidden("denied")

    with pytest.raises(Forbidden):
        await adapter.soft_delete_retention_seconds("gs://bk/")


@pytest.mark.asyncio
async def test_s3_deleted_versions_are_not_kept_recoverable(s3):
    """S3 has no soft delete: a deleted object version is gone."""
    adapter, _fake = s3
    assert await adapter.soft_delete_retention_seconds("s3://bk/") == 0


@pytest.mark.asyncio
async def test_s3_a_null_version_is_deleted_only_while_it_holds_the_listed_bytes(s3):
    """``versionid:null`` names whatever unversioned object is at the key, in any incarnation of a
    bucket with this name. It is read back (ETag and LastModified) right before its deletion, so a
    different object written at that key since the listing (for example in a bucket recreated under the same name in the same
    account) is refused and kept."""
    adapter, fake = s3
    fake.versioning = False
    fake.put("bk", "k", b"ours")
    [listed] = await _all(adapter, "s3://bk/")
    assert listed.version == "versionid:null" and listed.etag

    fake.objects.clear()
    fake.put("bk", "k", b"someone else's bytes")  # a new null-version object under the same key

    [result] = await adapter.delete_object_versions([listed])

    assert result.outcome is VersionDeleteOutcome.REFUSED
    assert fake.objects[("bk", "k")].data == b"someone else's bytes"
    assert not [c for c in fake.calls if c[0] == "delete_objects"]


@pytest.mark.asyncio
async def test_s3_a_null_version_listed_without_an_etag_is_refused_never_deleted_unbound(s3):
    adapter, fake = s3
    fake.versioning = False
    fake.put("bk", "k", b"ours")
    unbound = ObjectVersion(uri="s3://bk/k", version="versionid:null", kind=ObjectVersionKind.OBJECT, is_latest=True)

    [result] = await adapter.delete_object_versions([unbound])

    assert result.outcome is VersionDeleteOutcome.REFUSED
    assert ("bk", "k") in fake.objects


def _null_marker(fake: FakeS3, key: str) -> None:
    """A delete marker written while versioning was suspended: its version ID is ``null``."""
    fake.markers.append(("bk", key, "null"))


@pytest.mark.asyncio
async def test_s3_null_entries_are_marked_as_not_bound_to_one_bucket_incarnation(s3):
    adapter, fake = s3
    fake.versioning = False
    fake.put("bk", "plain", b"x")
    fake.versioning = True
    fake.put("bk", "versioned", b"y")
    _null_marker(fake, "gone")

    bound = {(e.uri.rsplit("/", 1)[-1], e.kind): e.incarnation_bound for e in await _all(adapter, "s3://bk/")}

    assert bound == {
        ("plain", ObjectVersionKind.OBJECT): False,
        ("versioned", ObjectVersionKind.OBJECT): True,
        ("gone", ObjectVersionKind.DELETE_MARKER): False,
    }
    assert all(e.modified_at is not None for e in await _all(adapter, "s3://bk/") if e.kind is ObjectVersionKind.OBJECT)


@pytest.mark.asyncio
async def test_s3_null_entries_still_as_listed_are_deleted(s3):
    adapter, fake = s3
    fake.versioning = False
    fake.put("bk", "plain", b"x")
    fake.versioning = True
    _null_marker(fake, "gone")

    results = await adapter.delete_object_versions(await _all(adapter, "s3://bk/"))

    assert [r.outcome for r in results] == [VersionDeleteOutcome.DELETED] * 2
    assert fake.objects == {} and fake.markers == []


@pytest.mark.asyncio
async def test_s3_deletions_carry_no_condition_s3_does_not_implement(s3):
    """S3 answers NotImplemented to an ``ETag`` on deleting a specific version (live, 2026-12-05: two
    legacy null objects were never deleted). Every entry is named by key and VersionId only."""
    adapter, fake = s3
    fake.versioning = False
    fake.put("bk", "plain", b"x")
    fake.versioning = True
    fake.put("bk", "versioned", b"y")

    await adapter.delete_object_versions(await _all(adapter, "s3://bk/"))

    sent = [item for name, call in fake.calls if name == "delete_objects" for item in call["Objects"]]
    assert sent and all(set(item) == {"Key", "VersionId"} for item in sent)


@pytest.mark.asyncio
async def test_s3_an_unsupported_request_is_refused_not_retried_as_unknown(s3):
    adapter, fake = s3
    fake.put("bk", "k", b"x")
    [entry] = await _all(adapter, "s3://bk/")
    fake.item_errors[("k", entry.version.removeprefix("versionid:"))] = "NotImplemented"

    [result] = await adapter.delete_object_versions([entry])

    assert result.outcome is VersionDeleteOutcome.REFUSED and result.reason == "NotImplemented"


@pytest.mark.asyncio
async def test_s3_a_null_object_replaced_by_identical_bytes_is_refused(s3):
    """Matching contents do not prove it is the object bioAF listed: a replacement written later
    has a later LastModified, and is kept."""
    adapter, fake = s3
    fake.versioning = False
    fake.put("bk", "k", b"same bytes")
    [listed] = await _all(adapter, "s3://bk/")

    fake.objects.clear()
    fake.put("bk", "k", b"same bytes")  # a replacement bucket's object: same key, same ETag

    [result] = await adapter.delete_object_versions([listed])

    assert fake.objects[("bk", "k")].etag == listed.etag
    assert result.outcome is VersionDeleteOutcome.REFUSED
    assert ("bk", "k") in fake.objects


@pytest.mark.asyncio
async def test_s3_a_null_marker_whose_key_now_holds_an_object_is_refused(s3):
    """A listed null delete marker carries no contents to bind to. If the null version at the key
    is now an object (for example in a recreated bucket), deleting ``null`` would remove those
    bytes, so it is refused."""
    adapter, fake = s3
    _null_marker(fake, "k")
    [listed] = await _all(adapter, "s3://bk/")
    assert listed.kind is ObjectVersionKind.DELETE_MARKER

    fake.markers.clear()
    fake.versioning = False
    fake.put("bk", "k", b"unrelated bytes")

    [result] = await adapter.delete_object_versions([listed])

    assert result.outcome is VersionDeleteOutcome.REFUSED
    assert fake.objects[("bk", "k")].data == b"unrelated bytes"
    assert not [c for c in fake.calls if c[0] == "delete_objects"]
