"""Destroy Storage removes every stored version, through the real adapters (versioned teardown).

The reported AWS failure: emptying a versioned S3 bucket deleted only current keys (adding delete
markers), left every historical version, and Terraform then failed with BucketNotEmpty. These run
the normal destroy operation against stateful S3 and GCS fakes: historical versions, delete
markers, null versions and several pages are all removed and emptiness is confirmed before
Terraform. A refused or unconfirmed deletion stops with exact confirmed progress, uploads stay
paused, and a File is marked deleted only when its current bytes were confirmed deleted.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.adapters.storage import versions as version_helpers
from app.adapters.storage.gcs import GcsStorageProvider
from app.adapters.storage.s3 import S3StorageProvider
from app.services import storage_identity
from app.services.storage_identity import StoreHealth, StoreReport
from app.services.terraform_executor import TerraformProgressEvent
from app.settings_contract import ComputeMode
from tests.support.fake_gcs import FakeClient, FakeGcs
from tests.support.fake_s3 import FakeS3

RAW = "bioaf-raw-acme-abc123"


async def _config(session, **kv):
    for k, v in kv.items():
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ).bindparams(k=k, v=v)
        )
    await session.commit()


@pytest_asyncio.fixture
async def deployed(session, admin_user):
    await _config(
        session,
        compute_deployed="false",
        storage_deployed="true",
        raw_bucket_name=RAW,
        results_bucket_name="null",
        storage_stack_uid="abc123",
    )
    return admin_user


def _s3_store(mode_adapter_factory, monkeypatch):
    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"
    fake = FakeS3(versioning=True)

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None, **_: fake)
    return adapter, fake, "s3"


def _gcs_store(mode_adapter_factory, monkeypatch):
    adapter = mode_adapter_factory(GcsStorageProvider, mode=ComputeMode.KUBERNETES)
    fake = FakeGcs(versioning=True)

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_gcs_client", lambda credentials=None: FakeClient(fake))
    return adapter, fake, "gs"


@pytest.fixture
def s3(mode_adapter_factory, monkeypatch):
    return _s3_store(mode_adapter_factory, monkeypatch)


@pytest.fixture
def gcs(mode_adapter_factory, monkeypatch):
    return _gcs_store(mode_adapter_factory, monkeypatch)


@pytest.fixture(params=["s3", "gcs"])
def store(request, mode_adapter_factory, monkeypatch):
    make = _s3_store if request.param == "s3" else _gcs_store
    return make(mode_adapter_factory, monkeypatch)


@pytest.fixture(autouse=True)
def small_pages(monkeypatch):
    """Two entries per page, so every bucket here spans several pages."""
    monkeypatch.setattr(version_helpers, "VERSION_PAGE_SIZE", 2)
    from app.adapters.storage import gcs as gcs_module, s3 as s3_module

    monkeypatch.setattr(gcs_module, "VERSION_PAGE_SIZE", 2)
    monkeypatch.setattr(s3_module, "VERSION_PAGE_SIZE", 2)


def _put(fake, key: str, data: bytes) -> None:
    fake.put(RAW, key, data)


def _delete_current(fake, key: str) -> None:
    if isinstance(fake, FakeS3):
        fake.delete_object(Bucket=RAW, Key=key)
    else:
        FakeClient(fake).bucket(RAW).blob(key).delete()


def _stored(fake) -> int:
    if isinstance(fake, FakeS3):
        return len(fake.objects) + len(fake.noncurrent) + len(fake.markers)
    return len(fake.objects) + len(fake.noncurrent)


# Provider-neutral setup, so each shared behavior is asserted against both adapters.


def _current(fake, key: str):
    """The provider's handle for the current version at ``key`` (S3 version ID, GCS generation)."""
    stored = fake.objects[(RAW, key)]
    return stored.version_id if isinstance(fake, FakeS3) else stored.generation


def _version(fake, handle) -> str:
    """The adapter's opaque version string for a provider handle."""
    return f"versionid:{handle}" if isinstance(fake, FakeS3) else f"generation:{handle}"


def _refuse(fake, key: str, handle) -> None:
    """The provider declines to delete this version (Object Lock / retention)."""
    if isinstance(fake, FakeS3):
        fake.item_errors[(key, handle)] = "AccessDenied"
    else:
        fake.retained.add((key, handle))


def _allow(fake, key: str, handle) -> None:
    if isinstance(fake, FakeS3):
        fake.item_errors.pop((key, handle), None)
    else:
        fake.retained.discard((key, handle))


def _fail(fake, key: str, handle) -> None:
    """Every deletion of this version fails with an answer whose effect is unknown."""
    if isinstance(fake, FakeS3):
        fake.item_errors[(key, handle)] = "InternalError"
    else:
        fake.failing.add((key, handle))


def _delete_version(fake, key: str, handle) -> None:
    """Remove one version directly at the provider (outside bioAF, or before a crash)."""
    if isinstance(fake, FakeS3):
        fake.delete_object(Bucket=RAW, Key=key, VersionId=handle)
    else:
        FakeClient(fake).bucket(RAW).blob(key, generation=handle).delete()


def _deny_listing(fake) -> None:
    if isinstance(fake, FakeS3):
        fake.list_error = "AccessDenied"
    else:
        from google.api_core.exceptions import Forbidden

        fake.list_error = Forbidden("denied")


def _lose_first_reply(fake) -> None:
    """The provider applies the first deletion call, but its answer is lost on the way back."""
    if not isinstance(fake, FakeS3):
        fake.lose_replies = 1
        return
    real = fake.delete_objects
    calls = {"n": 0}

    def lost_reply(Bucket, Delete, **kw):
        calls["n"] += 1
        result = real(Bucket=Bucket, Delete=Delete, **kw)
        if calls["n"] == 1:
            raise ConnectionError("reply lost")
        return result

    fake.delete_objects = lost_reply


def _count_units(adapter) -> dict:
    """Count tracked deletion units (one ``delete_object_versions`` call each)."""
    real = adapter.delete_object_versions
    units = {"n": 0}

    async def counting(versions):
        units["n"] += 1
        return await real(versions)

    adapter.delete_object_versions = counting
    return units


async def _file(session, org_id: int, scheme: str, key: str) -> None:
    uri = f"{scheme}://{RAW}/{key}"
    await session.execute(
        text(
            "INSERT INTO files (organization_id, filename, storage_uri, gcs_uri, file_type, storage_deleted, "
            "source_type) VALUES (:org, :name, :uri, :uri, 'other', false, 'upload')"
        ).bindparams(org=org_id, name=key, uri=uri)
    )
    await session.commit()


async def _deleted_flags(session) -> dict[str, bool]:
    return dict((await session.execute(text("SELECT filename, storage_deleted FROM files"))).all())


async def _destroy_ok(*_a):
    yield TerraformProgressEvent(event_type="apply_complete", message="done")


async def _run(session, user_id, adapter, inspect=None):
    from app.services.stack_deployment import destroy_storage

    terraform = {"calls": 0}

    async def tf(*a):
        terraform["calls"] += 1
        async for event in _destroy_ok(*a):
            yield event

    async def available(session, store, bucket):
        return StoreReport(store, bucket, StoreHealth.AVAILABLE, "discovered")

    inspect = inspect or available

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=adapter),
        patch.object(storage_identity, "inspect_bucket", side_effect=inspect),
        patch("app.services.stack_deployment._run_destroy", side_effect=tf),
        patch("app.services.storage_write_admission.drain", AsyncMock(return_value=[])),
        patch("app.services.stack_deployment.asyncio.sleep", AsyncMock()),
    ):
        events = [e async for e in destroy_storage(session, user_id=user_id)]
    await session.commit()
    return events, terraform["calls"]


async def _uploads_paused(session) -> bool:
    from app.services.storage_write_admission import paused

    return await paused(session) is not None


def _history(fake) -> None:
    """a: replaced twice (two historical versions); b: deleted (S3 adds a marker); c, d, e: current."""
    _put(fake, "a", b"a1")
    _put(fake, "a", b"a22")
    _put(fake, "a", b"a333")
    _put(fake, "b", b"bb")
    _delete_current(fake, "b")
    for key in ("c", "d", "e"):
        _put(fake, key, key.encode())


@pytest.mark.asyncio
async def test_every_version_and_marker_is_removed_before_terraform(session, deployed, store):
    adapter, fake, scheme = store
    _history(fake)
    await _file(session, deployed.organization_id, scheme, "a")

    events, terraform_calls = await _run(session, deployed.id, adapter)

    assert events[-1].event_type != "stack_error", events[-1].message
    assert _stored(fake) == 0
    assert terraform_calls == 1
    assert (await _deleted_flags(session)) == {"a": True}
    assert not await _uploads_paused(session)


@pytest.mark.asyncio
async def test_s3_null_versions_from_before_versioning_are_removed(session, deployed, s3):
    adapter, fake, _ = s3
    fake.versioning = False
    _put(fake, "legacy", b"old")
    fake.versioning = True
    _put(fake, "legacy", b"new")

    events, terraform_calls = await _run(session, deployed.id, adapter)

    assert events[-1].event_type != "stack_error", events[-1].message
    assert _stored(fake) == 0 and terraform_calls == 1


@pytest.mark.asyncio
async def test_a_refused_version_stops_with_confirmed_progress_and_uploads_paused(session, deployed, store):
    adapter, fake, scheme = store
    _history(fake)
    for key in ("a", "c"):
        await _file(session, deployed.organization_id, scheme, key)
    # The current version of "a" is under Object Lock / retention: refused; its history can still go.
    _refuse(fake, "a", _current(fake, "a"))

    events, terraform_calls = await _run(session, deployed.id, adapter)

    error = events[-1]
    assert error.event_type == "stack_error"
    assert error.extra["category"] == "versions_refused"
    assert "refused" in error.extra["step_detail"]
    assert "Object Lock" in error.extra["step_detail"] or "retention" in error.extra["step_detail"]
    assert terraform_calls == 0
    assert await _uploads_paused(session)
    # Only the locked current version remains; "a" is still readable, so it is not marked deleted.
    assert _stored(fake) == 1 and fake.objects[(RAW, "a")].data == b"a333"
    assert (await _deleted_flags(session)) == {"a": False, "c": True}
    steps = {e.extra["key"]: e.extra for e in events if e.event_type == "step"}
    assert steps[f"empty:{RAW}"]["state"] == "failed" or error.extra.get("effects") is not None


@pytest.mark.asyncio
async def test_rerunning_after_a_refusal_is_lifted_finishes_the_destroy(session, deployed, store):
    adapter, fake, scheme = store
    _history(fake)
    held = _current(fake, "c")
    _refuse(fake, "c", held)

    first, _ = await _run(session, deployed.id, adapter)
    assert first[-1].extra["category"] == "versions_refused"

    _allow(fake, "c", held)
    second, terraform_calls = await _run(session, deployed.id, adapter)

    assert second[-1].event_type != "stack_error", second[-1].message
    assert _stored(fake) == 0 and terraform_calls == 1


@pytest.mark.asyncio
async def test_an_unknown_outcome_is_reconciled_by_listing_again(session, deployed, store):
    adapter, fake, scheme = store
    _history(fake)
    _lose_first_reply(fake)

    events, terraform_calls = await _run(session, deployed.id, adapter)

    assert events[-1].event_type != "stack_error", events[-1].message
    assert _stored(fake) == 0 and terraform_calls == 1


@pytest.mark.asyncio
async def test_entries_that_appear_while_emptying_are_removed_before_emptiness_is_declared(session, deployed, store):
    adapter, fake, scheme = store
    _history(fake)
    real_list = adapter.list_object_versions
    calls = {"n": 0}

    async def listing(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            fake.put(RAW, "late", b"written meanwhile")
        return await real_list(*a, **kw)

    adapter.list_object_versions = listing

    events, terraform_calls = await _run(session, deployed.id, adapter)

    assert events[-1].event_type != "stack_error", events[-1].message
    assert _stored(fake) == 0 and terraform_calls == 1


@pytest.mark.asyncio
async def test_a_bucket_that_never_confirms_empty_stops_after_bounded_passes(session, deployed, store):
    adapter, fake, scheme = store
    _put(fake, "stuck", b"x")
    _fail(fake, "stuck", _current(fake, "stuck"))
    units = _count_units(adapter)

    events, terraform_calls = await _run(session, deployed.id, adapter)

    error = events[-1]
    assert error.event_type == "stack_error"
    assert error.extra["category"] == "not_empty"
    assert terraform_calls == 0
    assert await _uploads_paused(session)
    assert 1 < units["n"] <= 4


@pytest.mark.asyncio
async def test_a_denied_listing_is_never_read_as_empty(session, deployed, store):
    adapter, fake, scheme = store
    _history(fake)
    _deny_listing(fake)

    events, terraform_calls = await _run(session, deployed.id, adapter)

    assert events[-1].event_type == "stack_error"
    assert terraform_calls == 0
    assert _stored(fake) > 0


@pytest.mark.asyncio
async def test_a_listing_that_repeats_its_page_token_stops_instead_of_looping(session, deployed, store):
    adapter, fake, scheme = store
    _history(fake)
    from app.adapters.models import ObjectVersionPage

    async def stuck(*_a, **_kw):
        return ObjectVersionPage(versions=[], next_page_token="same")

    adapter.list_object_versions = stuck

    events, terraform_calls = await _run(session, deployed.id, adapter)

    assert events[-1].event_type == "stack_error"
    assert terraform_calls == 0


# --- review round 1: ownership at each mutation, readability-based loss, durable reconciliation ---


async def _effects(events) -> dict:
    return events[-1].extra.get("effects") or {}


@pytest.mark.asyncio
async def test_a_bucket_replaced_during_emptying_is_not_deleted_from_further(session, deployed, store):
    """Ownership is rechecked before each deletion, not only once before the first."""
    adapter, fake, scheme = store
    _history(fake)
    units = _count_units(adapter)
    checks = {"n": 0}

    async def replaced_after_first_batch(session, store, bucket):
        checks["n"] += 1
        # 1: the destroy's identity step. 2: before the first deletion. Then the bucket is foreign.
        health = StoreHealth.AVAILABLE if checks["n"] <= 2 else StoreHealth.WRONG_OWNER
        return StoreReport(store, bucket, health, "discovered")

    events, terraform_calls = await _run(session, deployed.id, adapter, inspect=replaced_after_first_batch)

    error = events[-1]
    assert error.event_type == "stack_error"
    assert error.extra["category"] == "wrong_owner"
    assert terraform_calls == 0
    assert await _uploads_paused(session)
    assert units["n"] == 1
    assert _stored(fake) > 0


@pytest.mark.asyncio
async def test_deleting_the_current_version_that_exposes_a_retained_one_keeps_the_file_readable(session, deployed, s3):
    """S3 makes the newest remaining version current again: the File is still readable."""
    adapter, fake, scheme = s3
    _history(fake)
    await _file(session, deployed.organization_id, scheme, "a")
    oldest_a = next(o.version_id for b, k, o in fake.noncurrent if k == "a")
    fake.item_errors[("a", oldest_a)] = "AccessDenied"

    events, _ = await _run(session, deployed.id, adapter)

    assert events[-1].extra["category"] == "versions_refused"
    assert fake.objects[(RAW, "a")].data == b"a1"
    assert (await _deleted_flags(session)) == {"a": False}


@pytest.mark.asyncio
async def test_a_lost_reply_then_a_refusal_reports_the_confirmed_deletions_and_lost_files(session, deployed, store):
    adapter, fake, scheme = store
    for key in ("x", "y", "z"):
        _put(fake, key, key.encode())
        await _file(session, deployed.organization_id, scheme, key)
    _refuse(fake, "z", _current(fake, "z"))
    _lose_first_reply(fake)

    events, terraform_calls = await _run(session, deployed.id, adapter)

    assert events[-1].extra["category"] == "versions_refused"
    effects = await _effects(events)
    assert effects["deleted_versions"] == 2
    assert effects["refused_versions"] == 1
    assert terraform_calls == 0
    assert (await _deleted_flags(session)) == {"x": True, "y": True, "z": False}


async def _ledger(session) -> list[tuple]:
    return (
        await session.execute(
            text(
                "SELECT storage_uri, version, kind, outcome FROM storage_version_deletions ORDER BY storage_uri, version"
            )
        )
    ).all()


@pytest.mark.asyncio
async def test_intent_is_recorded_before_the_provider_is_asked_to_delete(session, deployed, store):
    from app import database

    adapter, fake, scheme = store
    _history(fake)
    real = adapter.delete_object_versions
    seen: list[set] = []

    async def deleting(versions):
        async with database.async_session_factory() as other:
            rows = (
                await other.execute(
                    text("SELECT storage_uri, version FROM storage_version_deletions WHERE outcome = 'pending'")
                )
            ).all()
        pending = {(u, v) for u, v in rows}
        assert {(v.uri, v.version) for v in versions} <= pending
        seen.append(pending)
        return await real(versions)

    adapter.delete_object_versions = deleting

    events, terraform_calls = await _run(session, deployed.id, adapter)

    assert events[-1].event_type != "stack_error", events[-1].message
    assert seen and terraform_calls == 1
    # Once the bucket is confirmed empty, the per-version record is compacted away.
    assert await _ledger(session) == []


@pytest.mark.asyncio
async def test_a_restart_after_an_unrecorded_deletion_is_reconciled_from_the_recorded_intent(session, deployed, store):
    """A crash after the provider applied a deletion but before bioAF recorded it: the next run reconciles."""
    adapter, fake, scheme = store
    for key in ("x", "y", "z"):
        _put(fake, key, key.encode())
        await _file(session, deployed.organization_id, scheme, key)
    for key in ("x", "y"):
        handle = _current(fake, key)
        await session.execute(
            text(
                "INSERT INTO storage_version_deletions (bucket_name, storage_uri, version, kind, outcome) "
                "VALUES (:b, :u, :v, 'object', 'pending')"
            ).bindparams(b=RAW, u=f"{scheme}://{RAW}/{key}", v=_version(fake, handle))
        )
        _delete_version(fake, key, handle)
    await session.commit()
    _refuse(fake, "z", _current(fake, "z"))

    events, _ = await _run(session, deployed.id, adapter)

    assert events[-1].extra["category"] == "versions_refused"
    assert (await _effects(events))["deleted_versions"] == 2
    assert (await _deleted_flags(session)) == {"x": True, "y": True, "z": False}
    outcomes = {(u.rsplit("/", 1)[-1], o) for u, _v, _k, o in await _ledger(session)}
    assert outcomes == {("x", "deleted"), ("y", "deleted"), ("z", "refused")}


@pytest.mark.asyncio
async def test_progress_is_kept_across_runs_and_counted_once(session, deployed, store):
    adapter, fake, scheme = store
    for key in ("x", "y", "z"):
        _put(fake, key, key.encode())
    _refuse(fake, "z", _current(fake, "z"))

    first, _ = await _run(session, deployed.id, adapter)
    second, _ = await _run(session, deployed.id, adapter)

    assert (await _effects(first))["deleted_versions"] == 2
    assert (await _effects(second))["deleted_versions"] == 2


@pytest.mark.asyncio
async def test_emptying_stops_at_its_time_limit_with_resumable_progress(session, deployed, store, monkeypatch):
    from app.services import stack_deployment

    adapter, fake, scheme = store
    _history(fake)
    units = _count_units(adapter)
    ticks = iter([0.0, 0.0])
    monkeypatch.setattr(stack_deployment, "_clock", lambda: next(ticks, 10.0**9))

    events, terraform_calls = await _run(session, deployed.id, adapter)

    error = events[-1]
    assert error.extra["category"] == "time_limit"
    assert terraform_calls == 0
    assert await _uploads_paused(session)
    assert units["n"] == 1
    assert (await _effects(events))["deleted_versions"] == 2

    monkeypatch.setattr(stack_deployment, "_clock", lambda: 0.0)
    second, terraform_calls = await _run(session, deployed.id, adapter)
    assert second[-1].event_type != "stack_error", second[-1].message
    assert _stored(fake) == 0 and terraform_calls == 1


@pytest.mark.asyncio
async def test_each_tracked_deletion_unit_is_bounded(session, deployed, store, monkeypatch):
    from app.adapters.storage import gcs as gcs_module, s3 as s3_module
    from app.services import stack_deployment

    for module in (version_helpers, gcs_module, s3_module):
        monkeypatch.setattr(module, "VERSION_PAGE_SIZE", 10)
    monkeypatch.setattr(stack_deployment, "_DELETE_CHUNK", 3)
    adapter, fake, scheme = store
    _history(fake)
    entries = _stored(fake)  # 7 on GCS; 8 on S3, whose history also has a delete marker
    real = adapter.delete_object_versions
    sizes: list[int] = []

    async def deleting(versions):
        sizes.append(len(versions))
        return await real(versions)

    adapter.delete_object_versions = deleting

    events, _ = await _run(session, deployed.id, adapter)

    assert events[-1].event_type != "stack_error", events[-1].message
    assert sizes and max(sizes) <= 3 and sum(sizes) == entries


# --- review round 2: readability across later mutations, retried checks, evidence, bounded recovery ---


@pytest.mark.asyncio
async def test_a_file_marked_lost_is_unmarked_when_a_later_deletion_exposes_a_retained_version(session, deployed, s3):
    """A delete marker hides the key (File marked lost); removing it later exposes a retained version."""
    adapter, fake, scheme = s3
    _put(fake, "k", b"retained")
    retained = fake.objects[(RAW, "k")].version_id
    _put(fake, "k", b"newer")
    _delete_current(fake, "k")  # a marker on top: nothing readable at "k"
    marker = next(v for b, k, v in fake.markers if k == "k")
    await _file(session, deployed.organization_id, scheme, "k")
    fake.item_errors[("k", retained)] = "AccessDenied"
    fake.item_errors[("k", marker)] = "AccessDenied"

    first, _ = await _run(session, deployed.id, adapter)
    assert first[-1].extra["category"] == "versions_refused"
    assert (await _deleted_flags(session)) == {"k": True}

    del fake.item_errors[("k", marker)]  # the marker's hold is lifted; the old version stays locked
    second, _ = await _run(session, deployed.id, adapter)

    assert second[-1].extra["category"] == "versions_refused"
    assert fake.objects[(RAW, "k")].data == b"retained"
    assert (await _deleted_flags(session)) == {"k": False}


@pytest.mark.asyncio
async def test_a_readability_check_that_failed_is_retried_by_the_next_run(session, deployed, store):
    adapter, fake, scheme = store
    for key in ("x", "z"):
        _put(fake, key, key.encode())
        await _file(session, deployed.organization_id, scheme, key)
    _refuse(fake, "z", _current(fake, "z"))
    real = adapter.object_identity
    failing = {"on": True}

    async def head(uri):
        if failing["on"]:
            raise ConnectionError("no answer")
        return await real(uri)

    adapter.object_identity = head

    first, _ = await _run(session, deployed.id, adapter)
    assert first[-1].extra["category"] == "versions_refused"
    assert (await _deleted_flags(session)) == {"x": False, "z": False}  # unknown is never loss

    failing["on"] = False
    await _run(session, deployed.id, adapter)
    assert (await _deleted_flags(session)) == {"x": True, "z": False}


@pytest.mark.asyncio
async def test_completion_reports_every_runs_deletions_and_keeps_evidence_until_terraform_succeeds(
    session, deployed, store
):
    from app.services.stack_deployment import destroy_storage

    adapter, fake, scheme = store
    for key in ("x", "z"):
        _put(fake, key, key.encode())
    z = _current(fake, "z")
    _refuse(fake, "z", z)
    first, _ = await _run(session, deployed.id, adapter)
    assert first[-1].extra["category"] == "versions_refused"
    _allow(fake, "z", z)

    journal_at_terraform: list[int] = []

    async def tf(*_a):
        journal_at_terraform.append(len(await _ledger(session)))
        yield TerraformProgressEvent(event_type="apply_complete", message="done")

    async def available(session, store, bucket):
        return StoreReport(store, bucket, StoreHealth.AVAILABLE, "discovered")

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=adapter),
        patch.object(storage_identity, "inspect_bucket", side_effect=available),
        patch("app.services.stack_deployment._run_destroy", side_effect=tf),
        patch("app.services.storage_write_admission.drain", AsyncMock(return_value=[])),
        patch("app.services.stack_deployment.asyncio.sleep", AsyncMock()),
    ):
        events = [e async for e in destroy_storage(session, user_id=deployed.id)]
    await session.commit()

    done = events[-1]
    assert done.event_type == "stack_complete", done.message
    assert done.extra["effects"]["deleted_objects"] == 2
    steps = {e.extra["key"]: e.extra for e in events if e.event_type == "step"}
    assert steps[f"empty:{RAW}"]["detail"] == "2 objects deleted"
    assert journal_at_terraform == [2]
    assert await _ledger(session) == []


@pytest.mark.asyncio
async def test_recovery_reconciliation_works_in_bounded_chunks_within_the_time_limit(
    session, deployed, store, monkeypatch
):
    from app.services import stack_deployment

    adapter, fake, scheme = store
    _put(fake, "z", b"z")
    _refuse(fake, "z", _current(fake, "z"))
    for n in range(5):  # deletions a restart left unrecorded; their versions are already gone
        await session.execute(
            text(
                "INSERT INTO storage_version_deletions (bucket_name, storage_uri, version, kind, outcome) "
                "VALUES (:b, :u, :v, 'object', 'pending')"
            ).bindparams(b=RAW, u=f"{scheme}://{RAW}/gone{n}", v=_version(fake, 900000 + n))
        )
    await session.commit()
    monkeypatch.setattr(stack_deployment, "_DELETE_CHUNK", 2)
    calls = {"n": 0}

    def clock():
        # The deadline, the one deletion unit, and the first recovery chunk; then time is up.
        calls["n"] += 1
        return 0.0 if calls["n"] <= 3 else 10.0**9

    monkeypatch.setattr(stack_deployment, "_clock", clock)

    events, terraform_calls = await _run(session, deployed.id, adapter)

    assert events[-1].extra["category"] == "time_limit"
    assert terraform_calls == 0
    outcomes = [o for u, _v, _k, o in await _ledger(session) if "gone" in u]
    assert outcomes.count("deleted") == 2 and outcomes.count("pending") == 3


# --- review round 3: every readability read is inside the attempt's budget ---


async def _pending_checks(session, uris) -> None:
    for uri in uris:
        await session.execute(
            text(
                "INSERT INTO storage_file_reconciliations (bucket_name, storage_uri, state) VALUES (:b, :u, 'pending')"
            ).bindparams(b=RAW, u=uri)
        )
    await session.commit()


async def _check_states(session) -> list[str]:
    return list((await session.execute(text("SELECT state FROM storage_file_reconciliations ORDER BY id"))).scalars())


@pytest.mark.asyncio
async def test_readability_checks_stop_at_the_time_limit_and_keep_the_rest_pending(
    session, deployed, store, monkeypatch
):
    from app.services import stack_deployment

    adapter, fake, scheme = store
    _put(fake, "z", b"z")
    _refuse(fake, "z", _current(fake, "z"))
    uris = []
    for n in range(5):
        await _file(session, deployed.organization_id, scheme, f"gone{n}")
        uris.append(f"{scheme}://{RAW}/gone{n}")
    await _pending_checks(session, uris)
    reads = {"n": 0}
    real = adapter.object_identity

    async def head(uri):
        reads["n"] += 1
        return await real(uri)

    adapter.object_identity = head
    calls = {"n": 0}

    def clock():
        calls["n"] += 1  # the deadline, then one read; then time is up
        return 0.0 if calls["n"] <= 2 else 10.0**9

    monkeypatch.setattr(stack_deployment, "_clock", clock)

    events, terraform_calls = await _run(session, deployed.id, adapter)

    assert events[-1].extra["category"] == "time_limit"
    assert terraform_calls == 0
    assert reads["n"] == 1
    assert await _check_states(session) == ["done", "pending", "pending", "pending", "pending"]
    assert (await _deleted_flags(session))["gone0"] is True


@pytest.mark.asyncio
async def test_a_readability_read_that_never_answers_is_bounded_and_stays_pending(
    session, deployed, store, monkeypatch
):
    import asyncio

    from app.services import stack_deployment

    adapter, fake, scheme = store
    _put(fake, "z", b"z")
    _refuse(fake, "z", _current(fake, "z"))
    await _file(session, deployed.organization_id, scheme, "slow")
    await _pending_checks(session, [f"{scheme}://{RAW}/slow"])

    async def never(uri):
        await asyncio.Event().wait()

    adapter.object_identity = never
    monkeypatch.setattr(stack_deployment, "_READABILITY_TIMEOUT_SECONDS", 0.05)

    events, _ = await _run(session, deployed.id, adapter)

    assert events[-1].extra["category"] == "versions_refused"
    assert await _check_states(session) == ["pending"]
    assert (await _deleted_flags(session)) == {"slow": False}


@pytest.mark.asyncio
async def test_a_bucket_another_account_claims_right_after_the_ownership_check_is_never_deleted_from(
    session, deployed, s3
):
    """The ownership check before a deletion unit and the provider call are not atomic. If another
    AWS account claims the bucket name in between, S3 refuses the call (it names the installation's
    account), nothing in the other account's bucket is deleted, and the stop says the bucket no
    longer matches bioAF's records rather than blaming retention."""
    adapter, fake, scheme = s3
    await _config(session, aws_account_id="111111111111")
    fake.owners[RAW] = "111111111111"
    _put(fake, "k", b"theirs-after-replacement")
    checks = {"n": 0}

    async def claimed_right_after_the_unit_check(session, store, bucket):
        checks["n"] += 1
        if checks["n"] == 2:  # the check before the first deletion unit sees bioAF's bucket...
            fake.owners[RAW] = "222222222222"  # ...and another account claims the name right after
            return StoreReport(store, bucket, StoreHealth.AVAILABLE, "discovered")
        ours = fake.owners[RAW] == "111111111111"
        return StoreReport(store, bucket, StoreHealth.AVAILABLE if ours else StoreHealth.WRONG_OWNER, "discovered")

    events, terraform_calls = await _run(session, deployed.id, adapter, inspect=claimed_right_after_the_unit_check)

    error = events[-1]
    assert error.event_type == "stack_error"
    assert error.extra["category"] == "wrong_owner"
    assert error.extra["effects"]["deleted_versions"] == 0
    assert terraform_calls == 0
    assert await _uploads_paused(session)
    assert (RAW, "k") in fake.objects


@pytest.mark.asyncio
async def test_a_process_death_after_terraform_keeps_the_evidence_until_a_rerun_completes(session, deployed, store):
    """Terraform destroyed the buckets, but the process died before the operation's final commit.
    Clearing the storage configuration and pruning the deletion journal commit together, so nothing
    is lost: storage still reads as deployed, the journal keeps the confirmed deletions, and running
    Destroy Storage again finds the buckets gone, completes, and only then prunes the journal."""
    from app.services import stack_deployment

    adapter, fake, scheme = store
    user_id = deployed.id  # read before the rollback expires the loaded user
    for key in ("x", "y", "z"):
        _put(fake, key, key.encode())

    class ProcessDied(BaseException):
        pass

    async def die(*_a, **_k):
        raise ProcessDied()

    with patch.object(stack_deployment, "retire_storage_generation", die):
        with pytest.raises(ProcessDied):
            await _run(session, user_id, adapter)
    await session.rollback()

    assert _stored(fake) == 0
    assert len(await _ledger(session)) == 3
    deployed_flag = await session.execute(text("SELECT value FROM platform_config WHERE key = 'storage_deployed'"))
    assert deployed_flag.scalar_one() == "true"

    async def gone(session, store, bucket):
        return StoreReport(store, bucket, StoreHealth.NOT_FOUND, "discovered")

    events, terraform_calls = await _run(session, user_id, adapter, inspect=gone)

    assert events[-1].event_type == "stack_complete", events[-1].message
    assert events[-1].extra["effects"]["removed_outside"] == 1
    # The three deletions confirmed before the crash are reported, not lost with the journal.
    assert events[-1].extra["effects"]["deleted_objects"] == 3
    steps = {e.extra["key"]: e.extra for e in events if e.event_type == "step"}
    assert steps[f"empty:{RAW}"]["state"] == "already_removed"
    assert terraform_calls == 1
    assert await _ledger(session) == []
    assert not await _uploads_paused(session)


@pytest.mark.asyncio
async def test_a_refused_version_removed_outside_bioaf_is_never_counted_as_a_bioaf_deletion(session, deployed, store):
    """Someone removes a version bioAF was refused (for example after a hold expires) outside bioAF.
    The next run finds the bucket empty and completes; the totals count only the deletions bioAF
    confirmed, and the File at that key is recorded as no longer stored."""
    adapter, fake, scheme = store
    for key in ("x", "z"):
        _put(fake, key, key.encode())
        await _file(session, deployed.organization_id, scheme, key)
    z = _current(fake, "z")
    _refuse(fake, "z", z)

    first, _ = await _run(session, deployed.id, adapter)
    assert first[-1].extra["category"] == "versions_refused"
    assert first[-1].extra["effects"]["deleted_versions"] == 1
    assert (await _deleted_flags(session)) == {"x": True, "z": False}

    _allow(fake, "z", z)
    _delete_version(fake, "z", z)  # removed outside bioAF

    second, terraform_calls = await _run(session, deployed.id, adapter)

    done = second[-1]
    assert done.event_type == "stack_complete", done.message
    assert done.extra["effects"]["deleted_objects"] == 1
    steps = {e.extra["key"]: e.extra for e in second if e.event_type == "step"}
    assert steps[f"empty:{RAW}"]["detail"] == "1 object deleted"
    assert terraform_calls == 1
    assert (await _deleted_flags(session)) == {"x": True, "z": True}


@pytest.mark.asyncio
async def test_a_file_marked_lost_before_teardown_stays_marked_even_if_its_key_becomes_readable(session, deployed, s3):
    """Teardown unmarks only the Files it marked itself. A File recorded as lost by something else
    keeps that record even when a deletion exposes a retained version at its key: a key can hold a
    different upload, so key readability alone is not evidence that this File's bytes came back."""
    adapter, fake, scheme = s3
    _put(fake, "k", b"retained")
    retained = fake.objects[(RAW, "k")].version_id
    _put(fake, "k", b"newer")
    await _file(session, deployed.organization_id, scheme, "k")
    await session.execute(text("UPDATE files SET storage_deleted = true WHERE filename = 'k'"))
    await session.commit()
    fake.item_errors[("k", retained)] = "AccessDenied"

    events, _ = await _run(session, deployed.id, adapter)

    assert events[-1].extra["category"] == "versions_refused"
    assert fake.objects[(RAW, "k")].data == b"retained"
    assert (await _deleted_flags(session)) == {"k": True}


@pytest.mark.asyncio
async def test_a_running_reference_import_holds_the_destroy_until_it_settles(session, deployed, store, monkeypatch):
    """A URL import writes into the references bucket from bioAF's own process and counts as a
    writer until its operation settles. Through the real writer drain, Destroy Storage stops with
    nothing deleted, new uploads paused and Terraform not run; once the import settles, running it
    again empties the bucket and completes."""
    import functools
    import uuid

    from app.services import stack_deployment, storage_write_admission

    adapter, fake, scheme = store
    _put(fake, "k", b"reference bytes")
    # The real drain, without its 30-second wait.
    monkeypatch.setattr(storage_write_admission, "drain", functools.partial(storage_write_admission.drain, seconds=0))
    op_id = str(uuid.uuid4())
    await session.execute(
        text(
            "INSERT INTO reference_transfer_operations (id, organization_id, user_id, kind, state) "
            "VALUES (:id, :org, :user, 'import', 'running')"
        ).bindparams(id=op_id, org=deployed.organization_id, user=deployed.id)
    )
    await session.commit()

    async def available(session, store, bucket):
        return StoreReport(store, bucket, StoreHealth.AVAILABLE, "discovered")

    async def run():
        terraform = {"calls": 0}

        async def tf(*a):
            terraform["calls"] += 1
            async for event in _destroy_ok(*a):
                yield event

        with (
            patch("app.adapters.registry.get_storage_adapter", return_value=adapter),
            patch.object(storage_identity, "inspect_bucket", side_effect=available),
            patch("app.services.stack_deployment._run_destroy", side_effect=tf),
            patch("app.services.stack_deployment.asyncio.sleep", AsyncMock()),
        ):
            events = [e async for e in stack_deployment.destroy_storage(session, user_id=deployed.id)]
        await session.commit()
        return events, terraform["calls"]

    held, terraform_calls = await run()

    assert held[-1].event_type == "stack_error"
    assert held[-1].extra["category"] == "uploads_in_progress"
    assert "nothing was deleted" in held[-1].message.lower()
    # The import is bioAF's own work started for a user, named as such rather than counted as an upload.
    effects = held[-1].extra["effects"]
    assert [a["activity"] for a in effects["activities"]] == ["Importing reference data"]
    assert effects["uploads"] == []
    assert held[-1].extra["step_detail"] == (
        "bioAF is still saving files. Nothing was deleted. Try Destroy Storage again when this work has finished."
    )
    assert terraform_calls == 0
    assert _stored(fake) == 1
    assert await _uploads_paused(session)

    await session.execute(
        text("UPDATE reference_transfer_operations SET state = 'completed' WHERE id = :id").bindparams(id=op_id)
    )
    await session.commit()

    done, terraform_calls = await run()

    assert done[-1].event_type == "stack_complete", done[-1].message
    assert terraform_calls == 1
    assert _stored(fake) == 0


async def _feed_summaries(session, event_type: str) -> list[str]:
    rows = await session.execute(
        text("SELECT summary FROM activity_feed WHERE event_type = :t").bindparams(t=event_type)
    )
    return [r[0] for r in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cloud", "expected"),
    [
        ("aws", "Storage infrastructure destroyed (S3 buckets)"),
        ("gcp", "Storage infrastructure destroyed (GCS buckets, Pub/Sub)"),
    ],
)
async def test_the_activity_feed_names_the_storage_this_cloud_destroyed(session, deployed, s3, cloud, expected):
    from app.services.stack_deployment import destroy_storage

    adapter, fake, scheme = s3
    await _config(session, cloud_provider=cloud)

    async def available(session, store, bucket):
        return StoreReport(store, bucket, StoreHealth.AVAILABLE, "discovered")

    with (
        patch("app.adapters.registry.get_storage_adapter", return_value=adapter),
        patch.object(storage_identity, "inspect_bucket", side_effect=available),
        patch("app.services.stack_deployment._run_destroy", side_effect=_destroy_ok),
        patch("app.services.storage_write_admission.drain", AsyncMock(return_value=[])),
    ):
        events = [e async for e in destroy_storage(session, user_id=deployed.id, org_id=deployed.organization_id)]
    await session.commit()

    assert events[-1].event_type == "stack_complete", events[-1].message
    assert await _feed_summaries(session, "infrastructure.storage_destroyed") == [expected]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cloud", "expected"),
    [
        ("aws", "Storage infrastructure deployed (S3 buckets)"),
        ("gcp", "Storage infrastructure deployed (GCS buckets, Pub/Sub)"),
    ],
)
async def test_the_activity_feed_names_the_storage_this_cloud_deployed(session, admin_user, cloud, expected):
    from app.services import stack_deployment

    await _config(session, cloud_provider=cloud)
    with (
        patch.object(stack_deployment, "persist_outputs", AsyncMock()),
        patch.object(stack_deployment, "process_queued_components", AsyncMock()),
    ):
        await stack_deployment._after_storage_apply(session, admin_user.id, admin_user.organization_id, {})
    await session.commit()

    assert await _feed_summaries(session, "infrastructure.storage_deployed") == [expected]


async def _run_gcs_with_cloud(session, user_id, adapter):
    await _config(session, cloud_provider="gcp")
    return await _run(session, user_id, adapter)


@pytest.mark.asyncio
async def test_completion_discloses_how_long_google_cloud_keeps_deleted_data(session, deployed, gcs):
    """GCS soft delete keeps deleted objects recoverable (7 days by default). The completion says so
    instead of implying the bytes were erased at once."""
    adapter, fake, scheme = gcs
    _put(fake, "k", b"x")
    fake.soft_delete_seconds[RAW] = 7 * 24 * 3600

    events, _ = await _run_gcs_with_cloud(session, deployed.id, adapter)

    done = events[-1]
    assert done.event_type == "stack_complete", done.message
    assert done.message.endswith(
        "Google Cloud keeps the data this run deleted recoverable for 7 days under the buckets' soft-delete "
        "policy; data deleted earlier can stay recoverable longer."
    )
    assert done.extra["effects"]["soft_delete_retention_seconds"] == 7 * 24 * 3600


@pytest.mark.asyncio
async def test_the_disclosed_retention_is_the_policy_in_force_when_this_run_deleted(session, deployed, gcs):
    """Objects keep the retention in force when they were soft-deleted. A policy shortened while the
    run is deleting does not shorten what was already deleted, so the run discloses the policy it
    read before deleting."""
    adapter, fake, scheme = gcs
    _put(fake, "k", b"x")
    fake.soft_delete_seconds[RAW] = 30 * 24 * 3600
    real_delete = adapter.delete_object_versions

    async def delete_then_shorten_the_policy(versions):
        results = await real_delete(versions)
        fake.soft_delete_seconds[RAW] = 7 * 24 * 3600
        return results

    adapter.delete_object_versions = delete_then_shorten_the_policy

    events, _ = await _run_gcs_with_cloud(session, deployed.id, adapter)

    done = events[-1]
    assert done.event_type == "stack_complete", done.message
    assert "recoverable for 30 days" in done.message
    assert done.extra["effects"]["soft_delete_retention_seconds"] == 30 * 24 * 3600


@pytest.mark.asyncio
async def test_completion_adds_nothing_when_no_bucket_keeps_deleted_data(session, deployed, store):
    adapter, fake, scheme = store
    _put(fake, "k", b"x")

    events, _ = await _run(session, deployed.id, adapter)

    done = events[-1]
    assert done.event_type == "stack_complete", done.message
    assert "recoverable" not in done.message
    assert done.extra["effects"]["soft_delete_retention_seconds"] == 0


@pytest.mark.asyncio
async def test_an_unreadable_soft_delete_policy_is_disclosed_as_unknown_not_absent(session, deployed, gcs):
    from google.api_core.exceptions import Forbidden

    adapter, fake, scheme = gcs
    _put(fake, "k", b"x")
    fake.bucket_read_error = Forbidden("denied")

    events, terraform_calls = await _run_gcs_with_cloud(session, deployed.id, adapter)

    done = events[-1]
    assert done.event_type == "stack_complete", done.message
    assert terraform_calls == 1
    assert done.message.endswith(
        "bioAF could not read the buckets' soft-delete policy, so Google Cloud may still keep deleted data "
        "recoverable for a while."
    )
    assert done.extra["effects"]["soft_delete_retention_seconds"] is None


@pytest.mark.asyncio
async def test_a_same_account_replacement_right_after_the_ownership_check_keeps_its_null_versions(
    session, deployed, s3
):
    """The same AWS account deletes and recreates the bucket between the check before a deletion
    unit and the provider call. ExpectedBucketOwner cannot tell the incarnations apart, and
    ``versionid:null`` would name the replacement's unversioned object at the same key. The null entry
    is read back after that check and no longer matches, so the replacement's bytes are kept and the destroy stops as
    wrong_owner without counting a deletion."""
    adapter, fake, scheme = s3
    await _config(session, aws_account_id="111111111111")
    fake.owners[RAW] = "111111111111"
    fake.versioning = False
    _put(fake, "k", b"ours, written before versioning")
    fake.versioning = True
    checks = {"n": 0}

    async def recreated_right_after_the_unit_check(session, store, bucket):
        checks["n"] += 1
        if checks["n"] == 2:
            fake.objects.clear()
            fake.noncurrent.clear()
            fake.versioning = False  # a new bucket starts unversioned
            _put(fake, "k", b"unrelated bytes in the replacement")
            return StoreReport(store, bucket, StoreHealth.AVAILABLE, "discovered")
        healthy = checks["n"] < 2
        return StoreReport(store, bucket, StoreHealth.AVAILABLE if healthy else StoreHealth.WRONG_OWNER, "discovered")

    events, terraform_calls = await _run(session, deployed.id, adapter, inspect=recreated_right_after_the_unit_check)

    error = events[-1]
    assert error.event_type == "stack_error"
    assert error.extra["category"] == "wrong_owner"
    assert error.extra["effects"]["deleted_versions"] == 0
    assert terraform_calls == 0
    assert fake.objects[(RAW, "k")].data == b"unrelated bytes in the replacement"


def _legacy_null_entries(fake: FakeS3) -> None:
    """A bucket used before versioning: a null object and a null delete marker, plus versioned objects."""
    fake.versioning = False
    _put(fake, "legacy", b"written before versioning")
    fake.versioning = True
    fake.markers.append((RAW, "hidden", "null"))
    for key in ("a", "b", "c"):
        _put(fake, key, key.encode())


@pytest.mark.asyncio
async def test_null_entries_are_deleted_last_one_at_a_time_each_right_after_an_ownership_check(session, deployed, s3):
    adapter, fake, scheme = s3
    _legacy_null_entries(fake)
    trail: list = []
    real = adapter.delete_object_versions

    async def deleting(versions):
        trail.append([(v.uri.rsplit("/", 1)[-1], v.incarnation_bound) for v in versions])
        return await real(versions)

    adapter.delete_object_versions = deleting

    async def available(session, store, bucket):
        trail.append("check")
        return StoreReport(store, bucket, StoreHealth.AVAILABLE, "discovered")

    events, terraform_calls = await _run(session, deployed.id, adapter, inspect=available)

    assert events[-1].event_type == "stack_complete", events[-1].message
    assert _stored(fake) == 0 and terraform_calls == 1
    units = [i for i, t in enumerate(trail) if t != "check"]
    null_units = [i for i in units if not trail[i][0][1]]
    bound_units = [i for i in units if trail[i][0][1]]
    assert {trail[i][0][0] for i in null_units} == {"legacy", "hidden"}
    assert all(len(trail[i]) == 1 for i in null_units)
    assert max(bound_units) < min(null_units)
    assert all(trail[i - 1] == "check" for i in null_units)


async def _replaced_right_after_the_null_unit_check(session, deployed, adapter, fake, replace):
    """Run a destroy; the same account recreates the bucket right after the ownership check before
    the first null-entry unit."""
    checks = {"replaced": False}
    real = adapter.delete_object_versions

    async def deleting(versions):
        if any(not v.incarnation_bound for v in versions):
            assert checks["replaced"], "a null entry was deleted without the check that precedes it"
        return await real(versions)

    adapter.delete_object_versions = deleting

    async def inspect(session, store, bucket):
        if checks["replaced"]:
            return StoreReport(store, bucket, StoreHealth.WRONG_OWNER, "discovered")
        if fake.objects.keys() <= {(RAW, "legacy")} and not fake.noncurrent:
            # Only null entries remain: this is the check before the first null unit.
            replace()
            checks["replaced"] = True
        return StoreReport(store, bucket, StoreHealth.AVAILABLE, "discovered")

    return await _run(session, deployed.id, adapter, inspect=inspect)


@pytest.mark.asyncio
async def test_a_recreated_buckets_object_with_the_same_bytes_is_not_deleted(session, deployed, s3):
    adapter, fake, scheme = s3
    fake.versioning = False
    _put(fake, "legacy", b"identical bytes")
    fake.versioning = True

    def recreate():
        fake.objects.clear()
        fake.versioning = False
        _put(fake, "legacy", b"identical bytes")  # same key, same ETag, written later

    events, terraform_calls = await _replaced_right_after_the_null_unit_check(
        session, deployed, adapter, fake, recreate
    )

    assert events[-1].extra["category"] == "wrong_owner"
    assert terraform_calls == 0
    assert fake.objects[(RAW, "legacy")].data == b"identical bytes"


@pytest.mark.asyncio
async def test_a_stale_null_marker_never_deletes_a_recreated_buckets_object(session, deployed, s3):
    adapter, fake, scheme = s3
    fake.markers.append((RAW, "legacy", "null"))

    def recreate():
        fake.markers.clear()
        fake.versioning = False
        _put(fake, "legacy", b"unrelated bytes")

    events, terraform_calls = await _replaced_right_after_the_null_unit_check(
        session, deployed, adapter, fake, recreate
    )

    assert events[-1].extra["category"] == "wrong_owner"
    assert terraform_calls == 0
    assert fake.objects[(RAW, "legacy")].data == b"unrelated bytes"


@pytest.mark.asyncio
async def test_a_deferred_entry_with_an_earlier_unconfirmed_deletion_is_never_confirmed_while_listed(
    session, deployed, s3
):
    """An earlier run asked to delete a null entry and lost the answer (its journal row is pending).
    This run lists it again but defers it behind another entry, which is refused. A listed entry is
    present: it must not be confirmed deleted because its deletion was deferred."""
    adapter, fake, scheme = s3
    fake.versioning = False
    _put(fake, "legacy", b"still here")
    fake.versioning = True
    _put(fake, "z", b"z")
    _refuse(fake, "z", _current(fake, "z"))
    await _file(session, deployed.organization_id, scheme, "legacy")
    await session.execute(
        text(
            "INSERT INTO storage_version_deletions (bucket_name, storage_uri, version, kind, outcome, pass_token) "
            "VALUES (:b, :u, 'versionid:null', 'object', 'pending', 'an-earlier-run')"
        ).bindparams(b=RAW, u=f"s3://{RAW}/legacy")
    )
    await session.commit()

    events, terraform_calls = await _run(session, deployed.id, adapter)

    assert events[-1].extra["category"] == "versions_refused"
    assert events[-1].extra["effects"]["deleted_versions"] == 0
    assert terraform_calls == 0
    assert fake.objects[(RAW, "legacy")].data == b"still here"
    outcomes = {(u.rsplit("/", 1)[-1], o) for u, _v, _k, o in await _ledger(session)}
    assert ("legacy", "deleted") not in outcomes
    assert (await _deleted_flags(session)) == {"legacy": False}


@pytest.mark.asyncio
async def test_listing_stops_at_the_time_limit_even_when_no_page_has_anything_to_delete_yet(
    session, deployed, s3, monkeypatch
):
    """Pages holding only deferred entries start no deletion unit; the attempt's time limit still
    stops the listing between pages."""
    from app.services import stack_deployment

    adapter, fake, scheme = s3
    fake.versioning = False
    for n in range(10):  # five pages of two null entries, all deferred in the first pass
        _put(fake, f"legacy{n}", b"x")
    fake.versioning = True
    monkeypatch.setattr(stack_deployment, "_EMPTY_DEADLINE_SECONDS", 1)
    ticks = iter(range(0, 10**6, 2))  # every reading of the clock is two seconds later
    monkeypatch.setattr(stack_deployment, "_clock", lambda: next(ticks))
    pages = {"n": 0}
    real = adapter.list_object_versions

    async def listing(*a, **kw):
        pages["n"] += 1
        return await real(*a, **kw)

    adapter.list_object_versions = listing

    events, terraform_calls = await _run(session, deployed.id, adapter)

    assert events[-1].extra["category"] == "time_limit"
    assert terraform_calls == 0
    assert pages["n"] == 1
    assert _stored(fake) == 10
