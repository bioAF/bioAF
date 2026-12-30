"""A run's report.html and trace.tsv Files behave like any other File.

Owner decision (2026-12-14, fourth review): every launch's report and trace live under its own
launch id, so no other launch can write them; the Files are served, downloaded, moved and exported
like any other File, by their storage location. (An earlier special rule refused moved Files and
diverged from exports; it was removed.)
"""

from __future__ import annotations

import pytest
import pytest_asyncio

from app.models.experiment import Experiment
from app.models.pipeline_run import PipelineRun
from app.platform.platform_config_service import PlatformConfigService
from app.platform.run_diagnostics_layout import report_key, trace_key
from app.services.pipeline_output_service import PipelineOutputService
from tests.test_nextflow_metadata_registration import JOB, RAW
from tests.test_nextflow_metadata_registration import cloud as _cloud_fixture

pytestmark = pytest.mark.asyncio

# The same two-provider fixture: real GCS and S3 adapters over in-memory providers.
cloud = _cloud_fixture

LAUNCH = "d" * 32


@pytest_asyncio.fixture
async def run(session, admin_user):
    await PlatformConfigService.set(session, "raw_bucket_name", RAW)
    exp = Experiment(organization_id=admin_user.organization_id, name="Files Exp", status="processing")
    session.add(exp)
    await session.flush()
    r = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        submitted_by_user_id=admin_user.id,
        pipeline_name="nf-core/rnaseq",
        status="completed",
        compute_job_ref=JOB,
        k8s_job_name=JOB,
        provider_metadata={"job_name": JOB, "job_uid": "uid-mine", "launch_id": LAUNCH},
    )
    session.add(r)
    await session.commit()
    return r


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


async def _files(session, run, fake):
    fake.put(RAW, report_key(JOB, LAUNCH), b"<html>mine</html>")
    fake.put(RAW, trace_key(JOB, LAUNCH), b"task_id\tstatus\n1\tCOMPLETED\n")
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    await session.commit()
    return {f.filename: f for f in files}


async def test_report_and_trace_files_are_served_and_downloaded_like_any_file(client, admin_token, session, run, cloud):
    adapter, fake = cloud
    files = await _files(session, run, fake)
    assert files["report.html"].storage_uri == adapter.build_uri(RAW, report_key(JOB, LAUNCH))
    for name, data in (("report.html", b"<html>mine</html>"), ("trace.tsv", b"task_id\tstatus\n1\tCOMPLETED\n")):
        content = await client.get(f"/api/files/{files[name].id}/content", headers=_auth(admin_token))
        assert (content.status_code, content.content) == (200, data)
        download = await client.get(f"/api/files/{files[name].id}/download", headers=_auth(admin_token))
        assert download.status_code == 200
        assert "generation=" not in download.json()["download_url"]


async def test_a_report_file_linked_to_another_experiment_still_reads(
    client, admin_token, session, run, cloud, admin_user
):
    _, fake = cloud
    files = await _files(session, run, fake)
    other = Experiment(organization_id=admin_user.organization_id, name="Other Exp", status="processing")
    session.add(other)
    await session.commit()
    report = files["report.html"]
    linked = await client.post(
        f"/api/files/{report.id}/link", json={"experiment_id": other.id}, headers=_auth(admin_token)
    )
    assert linked.status_code == 200, linked.text
    content = await client.get(f"/api/files/{report.id}/content", headers=_auth(admin_token))
    assert (content.status_code, content.content) == (200, b"<html>mine</html>")


# -- the run page follows the report File (fifth review, finding 1) ------------------------------


def _install_compute(mode_adapter_factory, monkeypatch):
    from app.adapters import registry
    from app.adapters.compute.kubernetes import KubernetesComputeProvider
    from app.settings_contract import ComputeMode

    compute = mode_adapter_factory(KubernetesComputeProvider, mode=ComputeMode.KUBERNETES)
    compute._cluster_config = {"raw_bucket_name": RAW}
    monkeypatch.setattr(registry, "_compute_adapter", compute)
    return compute


async def _captured_report(cloud, run, data=b"<html>mine</html>"):
    """The report Nextflow wrote, recorded by this launch's capture (exact version)."""
    from app.platform.run_diagnostics_layout import pipeline_log_key

    adapter, fake = cloud
    fake.put(RAW, report_key(JOB, LAUNCH), data)
    ident = await adapter.object_identity(adapter.build_uri(RAW, report_key(JOB, LAUNCH)))
    meta = {
        "bioaf-job-uid": "uid-mine",
        "bioaf-run-id": str(run.id),
        "bioaf-report-version": ident.version,
        "bioaf-report-size": str(ident.size_bytes),
        "bioaf-trace-version": "absent",
    }
    fake.put(RAW, pipeline_log_key(JOB, LAUNCH), b"log", metadata=meta)


async def _run_report(client, token, run) -> str:
    resp = await client.get(f"/api/pipeline-runs/{run.id}/report", headers=_auth(token))
    assert resp.status_code == 200
    return resp.text


async def test_deleting_the_report_file_empties_the_run_report(
    client, admin_token, session, run, cloud, mode_adapter_factory, monkeypatch
):
    _install_compute(mode_adapter_factory, monkeypatch)
    await _captured_report(cloud, run)
    report = next(
        f for f in await PipelineOutputService.register_nextflow_metadata(session, run) if f.filename == "report.html"
    )
    await session.commit()
    assert "mine" in await _run_report(client, admin_token, run)
    deleted = await client.delete(f"/api/files/{report.id}", headers=_auth(admin_token))
    assert deleted.status_code == 200
    assert await _run_report(client, admin_token, run) == ""  # the archived version is not shown


async def test_a_moved_report_file_leaves_the_run_report_empty_as_on_gcp(
    client, admin_token, session, run, cloud, mode_adapter_factory, monkeypatch, admin_user
):
    """Sixth review, finding 2: the run page reads the run's own key, as GCP always did. After a
    File move removes the original object there, the run report is empty; the moved File itself
    keeps ordinary File access at its new location."""
    _install_compute(mode_adapter_factory, monkeypatch)
    await _captured_report(cloud, run)
    report = next(
        f for f in await PipelineOutputService.register_nextflow_metadata(session, run) if f.filename == "report.html"
    )
    other = Experiment(organization_id=admin_user.organization_id, name="Moved To", status="processing")
    session.add(other)
    await session.commit()
    linked = await client.post(
        f"/api/files/{report.id}/link", json={"experiment_id": other.id}, headers=_auth(admin_token)
    )
    assert linked.status_code == 200, linked.text
    assert await _run_report(client, admin_token, run) == ""
    content = await client.get(f"/api/files/{report.id}/content", headers=_auth(admin_token))
    assert (content.status_code, content.content) == (200, b"<html>mine</html>")


async def test_a_never_registered_report_shows_only_while_its_current_object_is_the_recorded_one(
    client, admin_token, session, run, cloud, mode_adapter_factory, monkeypatch
):
    _install_compute(mode_adapter_factory, monkeypatch)
    adapter, fake = cloud
    await _captured_report(cloud, run)
    assert "mine" in await _run_report(client, admin_token, run)
    await adapter.delete(adapter.build_uri(RAW, report_key(JOB, LAUNCH)))  # an older version stays readable
    assert await _run_report(client, admin_token, run) == ""


# -- a move keeps the resolved identity only for a proven copy (seventh review, finding 1) -------

TRACE_ORIGINAL = b"task_id\tname\tstatus\n1\tA\tCOMPLETED\n"


async def _unready_trace(session, run, cloud, monkeypatch, first_attempt):
    """Register the trace against its captured version, the first readiness read doing ``first_attempt``."""
    from app.platform.run_diagnostics_layout import pipeline_log_key

    adapter, fake = cloud
    fake.put(RAW, trace_key(JOB, LAUNCH), TRACE_ORIGINAL)
    ident = await adapter.object_identity(adapter.build_uri(RAW, trace_key(JOB, LAUNCH)))
    meta = {
        "bioaf-job-uid": "uid-mine",
        "bioaf-run-id": str(run.id),
        "bioaf-trace-version": ident.version,
        "bioaf-trace-size": str(ident.size_bytes),
        "bioaf-report-version": "absent",
    }
    fake.put(RAW, pipeline_log_key(JOB, LAUNCH), b"log", metadata=meta)
    original = adapter.object_identity
    calls = {"n": 0}

    async def identity(uri):
        calls["n"] += 1
        if calls["n"] == 2:  # the readiness read inside the first attempt
            return await first_attempt(uri, original)
        return await original(uri)

    monkeypatch.setattr(adapter, "object_identity", identity)
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    await session.commit()
    monkeypatch.setattr(adapter, "object_identity", original)
    trace = next(f for f in files if f.filename == "trace.tsv")
    await session.refresh(trace)
    assert trace.ready_at is None
    return trace


async def _move(client, token, session, trace, admin_user):
    other = Experiment(organization_id=admin_user.organization_id, name=f"Dest {trace.id}", status="processing")
    session.add(other)
    await session.commit()
    resp = await client.post(f"/api/files/{trace.id}/link", json={"experiment_id": other.id}, headers=_auth(token))
    assert resp.status_code == 200, resp.text
    await session.refresh(trace)
    return trace


async def _retry(session, trace):
    from app.services.file_verification_service import FileVerificationService

    await FileVerificationService.retry(session, trace.id, trace.organization_id)
    await session.commit()
    await session.refresh(trace)
    return trace


async def _timed_out(uri, original):
    raise TimeoutError("storage timed out")


async def test_a_refused_replacement_stays_unready_after_a_move_and_retry(
    client, admin_token, session, run, cloud, monkeypatch, admin_user
):
    _, fake = cloud

    async def replaced(uri, original):
        fake.put(RAW, trace_key(JOB, LAUNCH), b"task_id\tname\tstatus\n1\tA\tFAILED___\n")  # same size
        return await original(uri)

    trace = await _unready_trace(session, run, cloud, monkeypatch, replaced)
    trace = await _move(client, admin_token, session, trace, admin_user)
    assert (await _retry(session, trace)).ready_at is None


async def test_a_replacement_after_a_timeout_stays_unready_after_a_move_and_retry(
    client, admin_token, session, run, cloud, monkeypatch, admin_user
):
    _, fake = cloud
    trace = await _unready_trace(session, run, cloud, monkeypatch, _timed_out)
    fake.put(RAW, trace_key(JOB, LAUNCH), b"task_id\tname\tstatus\n9\tB\tFAILED\n")  # replaced before the move
    trace = await _move(client, admin_token, session, trace, admin_user)
    assert (await _retry(session, trace)).ready_at is None


async def test_an_unchanged_original_recovers_after_a_move_and_retry(
    client, admin_token, session, run, cloud, monkeypatch, admin_user
):
    trace = await _unready_trace(session, run, cloud, monkeypatch, _timed_out)
    trace = await _move(client, admin_token, session, trace, admin_user)
    assert (await _retry(session, trace)).ready_at is not None
    content = await client.get(f"/api/files/{trace.id}/content", headers=_auth(admin_token))
    assert content.content == TRACE_ORIGINAL


async def test_a_destination_changed_after_a_proven_move_stays_unready(
    client, admin_token, session, run, cloud, monkeypatch, admin_user
):
    adapter, fake = cloud
    trace = await _unready_trace(session, run, cloud, monkeypatch, _timed_out)
    trace = await _move(client, admin_token, session, trace, admin_user)
    bucket, key = adapter.parse_uri(trace.storage_uri)
    fake.put(bucket, key, b"task_id\tname\tstatus\n1\tA\tFAILED___\n")  # same size, at the destination
    assert (await _retry(session, trace)).ready_at is None


@pytest.mark.parametrize("leftover", ["other-bytes", "same-bytes-no-md5"])
async def test_an_interrupted_moves_copy_never_costs_the_original(
    client, admin_token, session, run, cloud, monkeypatch, admin_user, leftover
):
    """Eighth review, finding 2. A destination already holding this File's tagged copy (an earlier,
    interrupted move) is adopted only when its bytes provably match the source (native MD5).
    Otherwise exactly that leftover is removed and a fresh copy pinned to the source is made, so the
    original is never cleaned up in favour of an unproven copy and the File keeps correct bytes."""
    from app.services.file_organization import FileOrganizationService

    adapter, fake = cloud
    trace = await _unready_trace(session, run, cloud, monkeypatch, _timed_out)
    source_uri = trace.storage_uri
    other = Experiment(organization_id=admin_user.organization_id, name="Interrupted", status="processing")
    session.add(other)
    await session.commit()
    destination = await FileOrganizationService.planned_location(
        session, trace.storage_uri, file_uuid=trace.uuid, experiment_id=other.id, filename=trace.filename
    )
    bucket, key = adapter.parse_uri(destination)
    owner = FileOrganizationService._owner_metadata(trace.uuid, trace.organization_id)
    data = TRACE_ORIGINAL if leftover == "same-bytes-no-md5" else b"task_id\tname\tstatus\n1\tA\tFAILED___\n"
    fake.put(bucket, key, data, metadata=owner)
    if leftover == "same-bytes-no-md5":
        # A composite (GCS) or multipart (S3) object has no trustworthy native MD5.
        original_identity = adapter.object_identity

        async def no_md5(uri):
            ident = await original_identity(uri)
            return ident.model_copy(update={"native_md5": None}) if uri == destination else ident

        monkeypatch.setattr(adapter, "object_identity", no_md5)
        original_inspect = adapter.inspect_object

        async def inspect_no_md5(uri):
            obs = await original_inspect(uri)
            if uri == destination:
                obs = obs.model_copy(update={"identity": obs.identity.model_copy(update={"native_md5": None})})
            return obs

        monkeypatch.setattr(adapter, "inspect_object", inspect_no_md5)
    resp = await client.post(
        f"/api/files/{trace.id}/link", json={"experiment_id": other.id}, headers=_auth(admin_token)
    )
    assert resp.status_code == 200, resp.text
    await session.refresh(trace)
    assert trace.storage_uri == destination
    assert fake.objects.get((bucket, key)).data == TRACE_ORIGINAL  # a fresh, proven copy of the source
    content = await client.get(f"/api/files/{trace.id}/content", headers=_auth(admin_token))
    assert content.content == TRACE_ORIGINAL
    assert (await _retry(session, trace)).ready_at is not None
    assert source_uri != destination


# -- the last recoverable copy is never deleted (ninth review) ------------------------------------
#
# One rule for accepting a destination and retiring a source, on both clouds and with or without
# object versioning: a leftover is deleted only when it is proven to differ from a source that is
# still there; missing or inconclusive evidence keeps every copy; a pending cleanup never deletes
# the object being adopted; a destination replaced during publication is never adopted.


def _assert_shown(content, fake, data: bytes) -> None:
    """The File is shown as exactly ``data`` from supported storage. An S3 bucket that does not keep versions is
    unsupported storage (the documented support decision), so nothing in it is shown: refused, never served."""
    from tests.support.fake_s3 import FakeS3

    if isinstance(fake, FakeS3) and not fake.versioning:
        assert content.status_code == 409, content.text
        return
    assert (content.status_code, content.content) == (200, data)


@pytest.fixture(
    params=[("gcs", True), ("gcs", False), ("s3", True), ("s3", False)],
    ids=["gcs-versioned", "gcs-unversioned", "s3-versioned", "s3-unversioned"],
)
def store(request, mode_adapter_factory, monkeypatch):
    from app.adapters import registry
    from app.adapters.storage.gcs import GcsStorageProvider
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode
    from tests.support.fake_gcs import FakeClient, FakeGcs
    from tests.support.fake_s3 import FakeS3

    provider, versioning = request.param

    async def creds():
        return None

    if provider == "s3":
        adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
        adapter._region = "us-east-1"
        fake = FakeS3(versioning=versioning)
        monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None, **_: fake)
    else:
        adapter = mode_adapter_factory(GcsStorageProvider, mode=ComputeMode.KUBERNETES)
        fake = FakeGcs(versioning=versioning)
        monkeypatch.setattr(adapter, "_get_gcs_client", lambda credentials=None: FakeClient(fake))
    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(registry, "_storage_adapter", adapter)
    return adapter, fake


def _live(fake, uri, adapter):
    bucket, key = adapter.parse_uri(uri)
    stored = fake.objects.get((bucket, key))
    return None if stored is None else stored.data


async def _ready_trace(session, run, store):
    from app.platform.run_diagnostics_layout import pipeline_log_key

    adapter, fake = store
    fake.put(RAW, trace_key(JOB, LAUNCH), TRACE_ORIGINAL)
    ident = await adapter.object_identity(adapter.build_uri(RAW, trace_key(JOB, LAUNCH)))
    meta = {
        "bioaf-job-uid": "uid-mine",
        "bioaf-run-id": str(run.id),
        "bioaf-trace-version": ident.version,
        "bioaf-trace-size": str(ident.size_bytes),
        "bioaf-report-version": "absent",
    }
    fake.put(RAW, pipeline_log_key(JOB, LAUNCH), b"log", metadata=meta)
    files = await PipelineOutputService.register_nextflow_metadata(session, run)
    await session.commit()
    trace = next(f for f in files if f.filename == "trace.tsv")
    await session.refresh(trace)
    assert trace.ready_at is not None
    return trace


async def _experiment(session, admin_user, name):
    exp = Experiment(organization_id=admin_user.organization_id, name=name, status="processing")
    session.add(exp)
    await session.commit()
    return exp


async def _destination(session, trace, experiment_id):
    from app.services.file_organization import FileOrganizationService

    return await FileOrganizationService.planned_location(
        session, trace.storage_uri, file_uuid=trace.uuid, experiment_id=experiment_id, filename=trace.filename
    )


async def _interrupted_copy(session, store, trace, experiment_id):
    """What an earlier move left when its transaction rolled back after the copy: this File's tagged
    copy at the destination, the File still naming its source."""
    from app.services.file_organization import FileOrganizationService

    adapter, _ = store
    destination = await _destination(session, trace, experiment_id)
    source = await adapter.object_identity(trace.storage_uri)
    owner = FileOrganizationService._owner_metadata(trace.uuid, trace.organization_id)
    await adapter.copy_create_only(trace.storage_uri, destination, source_identity=source, metadata=owner)
    return destination


def _without_native_md5(monkeypatch, adapter, uri):
    """The object at ``uri`` reports no trustworthy native MD5 (a composite or multipart object)."""
    original_identity = adapter.object_identity
    original_inspect = adapter.inspect_object

    async def identity(u):
        ident = await original_identity(u)
        return ident.model_copy(update={"native_md5": None}) if u == uri else ident

    async def inspect(u):
        obs = await original_inspect(u)
        if u == uri:
            obs = obs.model_copy(update={"identity": obs.identity.model_copy(update={"native_md5": None})})
        return obs

    monkeypatch.setattr(adapter, "object_identity", identity)
    monkeypatch.setattr(adapter, "inspect_object", inspect)


async def _link(client, token, file_id, experiment_id):
    return await client.post(f"/api/files/{file_id}/link", json={"experiment_id": experiment_id}, headers=_auth(token))


@pytest.mark.parametrize("readiness", ["ready", "awaiting"])
async def test_a_retried_move_whose_source_is_gone_keeps_the_remaining_copy(
    client, admin_token, session, run, store, monkeypatch, admin_user, readiness
):
    """Finding 1: the source vanished after an interrupted move's copy. The tagged copy is now the
    only live copy: it is kept and the File points at it (as on main), never deleted. Its bytes are
    not proven, so a File awaiting first readiness is not made ready from them."""
    adapter, fake = store
    if readiness == "ready":
        trace = await _ready_trace(session, run, store)
    else:
        trace = await _unready_trace(session, run, store, monkeypatch, _timed_out)
    source_uri = trace.storage_uri
    other = await _experiment(session, admin_user, "Retry Target")
    destination = await _interrupted_copy(session, store, trace, other.id)
    await adapter.delete(source_uri)

    resp = await _link(client, admin_token, trace.id, other.id)

    assert resp.status_code == 200, resp.text
    assert _live(fake, destination, adapter) == TRACE_ORIGINAL
    await session.refresh(trace)
    assert trace.storage_uri == destination
    # The move could not prove the copy (its source is gone), but the provider's digest recorded when the trace
    # was registered proves the copy's bytes: the File is shown, as exactly those bytes (round 10 item 7).
    content = await client.get(f"/api/files/{trace.id}/content", headers=_auth(admin_token))
    _assert_shown(content, fake, TRACE_ORIGINAL)
    if readiness == "awaiting":
        assert (await _retry(session, trace)).ready_at is None


@pytest.mark.parametrize("fault", ["timeout", "source-vanishes"])
async def test_an_inconclusive_comparison_keeps_every_copy(
    client, admin_token, session, run, store, monkeypatch, admin_user, fault
):
    """Finding 1: a comparison that cannot finish (a timeout, or the source disappearing during the
    check, its read failing) is not a proven mismatch. Nothing is deleted and nothing moves; a later retry recovers."""
    from app.adapters.models import StorageObjectNotFound

    adapter, fake = store
    trace = await _ready_trace(session, run, store)
    source_uri = trace.storage_uri
    other = await _experiment(session, admin_user, "Inconclusive")
    destination = await _interrupted_copy(session, store, trace, other.id)
    _without_native_md5(monkeypatch, adapter, destination)
    original_md5 = adapter.stream_md5
    faults = {"left": 1}

    async def stream_md5(identity, **kw):
        if faults["left"]:
            faults["left"] -= 1
            if fault == "timeout":
                raise TimeoutError("storage timed out")
            await adapter.delete(source_uri)
            raise StorageObjectNotFound(identity.uri)
        return await original_md5(identity, **kw)

    monkeypatch.setattr(adapter, "stream_md5", stream_md5)

    resp = await _link(client, admin_token, trace.id, other.id)

    assert resp.status_code == 409, resp.text
    assert _live(fake, destination, adapter) == TRACE_ORIGINAL
    if fault == "timeout":
        assert _live(fake, source_uri, adapter) == TRACE_ORIGINAL
    await session.refresh(trace)
    assert trace.storage_uri == source_uri

    retried = await _link(client, admin_token, trace.id, other.id)
    assert retried.status_code == 200, retried.text
    await session.refresh(trace)
    assert trace.storage_uri == destination
    content = await client.get(f"/api/files/{trace.id}/content", headers=_auth(admin_token))
    if fault == "timeout":
        # The source was still there: the retried move proved its copy, so the File is shown.
        _assert_shown(content, fake, TRACE_ORIGINAL)
    else:
        # The source vanished before the copy could be proved: kept, not shown until verified again.
        assert content.status_code == 409


@pytest.mark.parametrize("when", ["before-the-worker-retries", "after-a-restart"])
async def test_returning_to_an_earlier_experiment_keeps_the_file_readable(
    client, admin_token, session, run, store, monkeypatch, admin_user, when
):
    """Finding 2: A, then B with removing A timing out, then back to A. The pending removal of A is
    never carried out against the copy being adopted, and B is removed only once A is current."""
    from datetime import timedelta

    from app.services import storage_cleanup

    adapter, fake = store
    trace = await _ready_trace(session, run, store)
    a = await _experiment(session, admin_user, "Earlier A")
    b = await _experiment(session, admin_user, "Then B")
    assert (await _link(client, admin_token, trace.id, a.id)).status_code == 200
    await session.refresh(trace)
    a_uri = trace.storage_uri
    original_delete = adapter.delete_if_unchanged
    timeouts = {"left": 1}

    async def delete_if_unchanged(identity):
        if identity.uri == a_uri and timeouts["left"]:
            timeouts["left"] -= 1
            raise TimeoutError("storage timed out")
        return await original_delete(identity)

    monkeypatch.setattr(adapter, "delete_if_unchanged", delete_if_unchanged)
    assert (await _link(client, admin_token, trace.id, b.id)).status_code == 200
    await session.refresh(trace)
    b_uri = trace.storage_uri
    assert trace.pending_storage_cleanup["uri"] == a_uri
    if when == "after-a-restart":
        later = storage_cleanup._now() + timedelta(hours=2)
        monkeypatch.setattr(storage_cleanup, "_now", lambda: later)
        await storage_cleanup.reconcile_due()

    resp = await _link(client, admin_token, trace.id, a.id)

    assert resp.status_code == 200, resp.text
    await storage_cleanup.reconcile_due()
    session.expire_all()
    await session.refresh(trace)
    assert trace.storage_uri == a_uri
    assert trace.pending_storage_cleanup is None
    assert _live(fake, a_uri, adapter) == TRACE_ORIGINAL
    assert _live(fake, b_uri, adapter) is None
    content = await client.get(f"/api/files/{trace.id}/content", headers=_auth(admin_token))
    _assert_shown(content, fake, TRACE_ORIGINAL)


async def test_a_destination_replaced_during_publication_is_never_adopted(
    client, admin_token, session, run, store, monkeypatch, admin_user
):
    """Finding 3: equal-size data replaces the copy after the provider stored it and before the
    adapter returned. Both clouds refuse the move and keep the source and the File unchanged."""
    from tests.support.fake_gcs import FakeGcs

    adapter, fake = store
    trace = await _ready_trace(session, run, store)
    source_uri = trace.storage_uri
    other = await _experiment(session, admin_user, "Replaced")
    destination = await _destination(session, trace, other.id)
    bucket, key = adapter.parse_uri(destination)
    replacement = b"task_id\tname\tstatus\n1\tA\tFAILED___\n"
    assert len(replacement) == len(TRACE_ORIGINAL)
    if isinstance(fake, FakeGcs):
        fake.after_publish = lambda: fake.put(bucket, key, replacement)
    else:
        original_head = fake.head_object
        done = {"replaced": False}

        def head(Bucket, Key, **kw):
            if Key == key and not done["replaced"]:
                done["replaced"] = True
                fake.put(Bucket, Key, replacement)
            return original_head(Bucket=Bucket, Key=Key, **kw)

        monkeypatch.setattr(fake, "head_object", head)

    resp = await _link(client, admin_token, trace.id, other.id)

    assert resp.status_code == 409, resp.text
    assert _live(fake, source_uri, adapter) == TRACE_ORIGINAL
    await session.refresh(trace)
    assert trace.storage_uri == source_uri
    content = await client.get(f"/api/files/{trace.id}/content", headers=_auth(admin_token))
    _assert_shown(content, fake, TRACE_ORIGINAL)


# -- deletion needs positive evidence (tenth review) ----------------------------------------------


@pytest.mark.parametrize("readiness", ["ready", "awaiting"])
async def test_a_retry_after_the_source_changed_keeps_the_good_copy(
    client, admin_token, session, run, store, monkeypatch, admin_user, readiness
):
    """Finding 1: an interrupted move left a good copy, then only the source was replaced with
    equal-size data. A difference does not say which side is right, so the copy is kept unless the
    source is proven to be the File's recorded bytes. Nothing is deleted or moved."""
    adapter, fake = store
    if readiness == "ready":
        trace = await _ready_trace(session, run, store)
    else:
        trace = await _unready_trace(session, run, store, monkeypatch, _timed_out)
    source_uri = trace.storage_uri
    other = await _experiment(session, admin_user, "Source Changed")
    destination = await _interrupted_copy(session, store, trace, other.id)
    bucket, key = adapter.parse_uri(source_uri)
    fake.put(bucket, key, b"task_id\tname\tstatus\n1\tA\tFAILED___\n")  # same size

    resp = await _link(client, admin_token, trace.id, other.id)

    assert resp.status_code == 409, resp.text
    assert _live(fake, destination, adapter) == TRACE_ORIGINAL
    await session.refresh(trace)
    assert trace.storage_uri == source_uri


@pytest.mark.parametrize("damage", ["removed", "replaced"])
async def test_delayed_cleanup_keeps_the_source_when_the_destination_is_not_confirmed(
    client, admin_token, session, run, store, monkeypatch, admin_user, damage
):
    """Finding 2: removing the source timed out after a successful move; the destination was then
    removed or replaced. The cleanup worker (and the startup pass) confirms the committed
    destination before retiring the source, and keeps the source and its record when it cannot."""
    from datetime import timedelta

    from app.services import storage_cleanup

    adapter, fake = store
    trace = await _ready_trace(session, run, store)
    source_uri = trace.storage_uri
    other = await _experiment(session, admin_user, "Cleanup Later")
    original_delete = adapter.delete_if_unchanged
    timeouts = {"left": 1}

    async def delete_if_unchanged(identity):
        if identity.uri == source_uri and timeouts["left"]:
            timeouts["left"] -= 1
            raise TimeoutError("storage timed out")
        return await original_delete(identity)

    monkeypatch.setattr(adapter, "delete_if_unchanged", delete_if_unchanged)
    assert (await _link(client, admin_token, trace.id, other.id)).status_code == 200
    await session.refresh(trace)
    destination = trace.storage_uri
    assert trace.pending_storage_cleanup["uri"] == source_uri
    if damage == "removed":
        await adapter.delete(destination)
    else:
        bucket, key = adapter.parse_uri(destination)
        fake.put(bucket, key, b"task_id\tname\tstatus\n1\tA\tFAILED___\n")
    later = storage_cleanup._now() + timedelta(hours=2)
    monkeypatch.setattr(storage_cleanup, "_now", lambda: later)

    await storage_cleanup.reconcile_due()

    assert _live(fake, source_uri, adapter) == TRACE_ORIGINAL
    session.expire_all()
    await session.refresh(trace)
    assert trace.pending_storage_cleanup["uri"] == source_uri


async def test_a_copy_replaced_during_its_comparison_is_never_adopted(
    client, admin_token, session, run, store, monkeypatch, admin_user
):
    """Finding 3: the reused copy has no native checksum; it is replaced after its pinned digest was
    computed. The live destination is checked again before adoption, as for a fresh copy."""
    adapter, fake = store
    trace = await _ready_trace(session, run, store)
    source_uri = trace.storage_uri
    other = await _experiment(session, admin_user, "Replaced While Compared")
    destination = await _interrupted_copy(session, store, trace, other.id)
    _without_native_md5(monkeypatch, adapter, destination)
    bucket, key = adapter.parse_uri(destination)
    original_md5 = adapter.stream_md5

    async def stream_md5(identity, **kw):
        digest = await original_md5(identity, **kw)
        if identity.uri == destination:
            fake.put(bucket, key, b"task_id\tname\tstatus\n1\tA\tFAILED___\n")
        return digest

    monkeypatch.setattr(adapter, "stream_md5", stream_md5)

    resp = await _link(client, admin_token, trace.id, other.id)

    assert resp.status_code == 409, resp.text
    assert _live(fake, source_uri, adapter) == TRACE_ORIGINAL
    await session.refresh(trace)
    assert trace.storage_uri == source_uri


# -- eleventh review ----------------------------------------------------------------------------


async def _moved_with_pending_source(client, token, session, trace, store, monkeypatch, admin_user):
    """Move ``trace`` with the first removal of its source timing out: the source stays pending."""
    adapter, _ = store
    source_uri = trace.storage_uri
    other = await _experiment(session, admin_user, f"Pending {trace.id}")
    original_delete = adapter.delete_if_unchanged
    timeouts = {"left": 1}

    async def delete_if_unchanged(identity):
        if identity.uri == source_uri and timeouts["left"]:
            timeouts["left"] -= 1
            raise TimeoutError("storage timed out")
        return await original_delete(identity)

    monkeypatch.setattr(adapter, "delete_if_unchanged", delete_if_unchanged)
    assert (await _link(client, token, trace.id, other.id)).status_code == 200
    await session.refresh(trace)
    assert trace.pending_storage_cleanup["uri"] == source_uri
    return source_uri, trace.storage_uri


@pytest.mark.parametrize("worker_pass", [False, True], ids=["retried-at-once", "after-a-worker-pass"])
async def test_a_delete_whose_reply_was_lost_finishes_on_retry(
    client, admin_token, session, run, store, monkeypatch, admin_user, worker_pass
):
    """Finding 1: the delete removed the source and then the File's object, but the reply was lost,
    so the transaction rolled back and the pending record returned. Both objects are confirmed
    absent, so a retried delete settles the record and finishes."""
    from datetime import timedelta

    from app.services import storage_cleanup

    adapter, fake = store
    trace = await _ready_trace(session, run, store)
    source_uri, destination = await _moved_with_pending_source(
        client, admin_token, session, trace, store, monkeypatch, admin_user
    )
    original = adapter.delete
    lost = {"left": 1}

    async def delete(uri):
        await original(uri)
        if uri == destination and lost["left"]:
            lost["left"] -= 1
            raise ConnectionError("reply lost")

    monkeypatch.setattr(adapter, "delete", delete)
    first = await client.delete(f"/api/files/{trace.id}", headers=_auth(admin_token))
    assert first.status_code == 502
    assert _live(fake, source_uri, adapter) is None and _live(fake, destination, adapter) is None
    if worker_pass:
        later = storage_cleanup._now() + timedelta(hours=2)
        monkeypatch.setattr(storage_cleanup, "_now", lambda: later)
        await storage_cleanup.reconcile_due()

    again = await client.delete(f"/api/files/{trace.id}", headers=_auth(admin_token))

    assert again.status_code == 200, again.text
    session.expire_all()
    await session.refresh(trace)
    assert trace.deleted_at is not None
    assert trace.pending_storage_cleanup is None


async def test_a_delete_keeps_a_live_source_whose_destination_is_gone(
    client, admin_token, session, run, store, monkeypatch, admin_user
):
    """Finding 1, the protected case: the source is still live and the destination is gone. The
    source is the last copy, so the delete refuses (502) and keeps it and its record."""
    adapter, fake = store
    trace = await _ready_trace(session, run, store)
    source_uri, destination = await _moved_with_pending_source(
        client, admin_token, session, trace, store, monkeypatch, admin_user
    )
    await adapter.delete(destination)

    resp = await client.delete(f"/api/files/{trace.id}", headers=_auth(admin_token))

    assert resp.status_code == 502
    assert _live(fake, source_uri, adapter) == TRACE_ORIGINAL
    session.expire_all()
    await session.refresh(trace)
    assert trace.deleted_at is None
    assert trace.pending_storage_cleanup["uri"] == source_uri


async def test_a_timeout_on_the_final_destination_read_is_the_inconclusive_409(
    client, admin_token, session, run, store, monkeypatch, admin_user
):
    """Finding 3: the digests matched, then the live destination read timed out. That is an
    inconclusive comparison (the approved 409), not a server error; both copies stay and a later
    link succeeds."""
    adapter, fake = store
    trace = await _ready_trace(session, run, store)
    source_uri = trace.storage_uri
    other = await _experiment(session, admin_user, "Final Read")
    destination = await _interrupted_copy(session, store, trace, other.id)
    _without_native_md5(monkeypatch, adapter, destination)
    patched_identity = adapter.object_identity
    original_md5 = adapter.stream_md5
    state = {"digested": False, "timeouts": 1}

    async def stream_md5(identity, **kw):
        digest = await original_md5(identity, **kw)
        if identity.uri == destination:
            state["digested"] = True
        return digest

    async def object_identity(uri):
        if uri == destination and state["digested"] and state["timeouts"]:
            state["timeouts"] -= 1
            raise TimeoutError("storage timed out")
        return await patched_identity(uri)

    monkeypatch.setattr(adapter, "stream_md5", stream_md5)
    monkeypatch.setattr(adapter, "object_identity", object_identity)

    resp = await _link(client, admin_token, trace.id, other.id)

    assert resp.status_code == 409, resp.text
    assert "could not be checked" in resp.json()["detail"]
    assert _live(fake, source_uri, adapter) == TRACE_ORIGINAL
    assert _live(fake, destination, adapter) == TRACE_ORIGINAL
    retried = await _link(client, admin_token, trace.id, other.id)
    assert retried.status_code == 200, retried.text


# -- twelfth review -----------------------------------------------------------------------------


async def _lost_reply_delete(client, token, session, run, store, monkeypatch, admin_user):
    """A move whose source cleanup timed out, then a delete that removed both objects but lost its
    reply: the pending record is back and neither object is live."""
    adapter, fake = store
    trace = await _ready_trace(session, run, store)
    source_uri, destination = await _moved_with_pending_source(
        client, token, session, trace, store, monkeypatch, admin_user
    )
    original = adapter.delete
    lost = {"left": 1}

    async def delete(uri):
        await original(uri)
        if uri == destination and lost["left"]:
            lost["left"] -= 1
            raise ConnectionError("reply lost")

    monkeypatch.setattr(adapter, "delete", delete)
    assert (await client.delete(f"/api/files/{trace.id}", headers=_auth(token))).status_code == 502
    assert _live(fake, source_uri, adapter) is None and _live(fake, destination, adapter) is None
    return trace, source_uri, destination


def _count_deletes(monkeypatch, adapter):
    calls = []
    for name in ("delete", "delete_if_unchanged"):
        original = getattr(adapter, name)

        async def counted(arg, _original=original, _name=name):
            calls.append(_name)
            return await _original(arg)

        monkeypatch.setattr(adapter, name, counted)
    return calls


@pytest.mark.parametrize("replaced", [False, True], ids=["both-gone", "destination-replaced"])
@pytest.mark.parametrize("worker_pass", [False, True], ids=["retried-at-once", "after-a-worker-pass"])
async def test_a_retried_delete_writes_nothing_while_storage_is_paused(
    client, admin_token, session, run, store, monkeypatch, admin_user, replaced, worker_pass
):
    """Finding 1: with storage writes paused, neither the worker nor a retried delete settles the
    record or deletes anything; a replacement at the destination stays."""
    from datetime import timedelta

    from app.services import storage_cleanup, storage_write_admission

    adapter, fake = store
    trace, source_uri, destination = await _lost_reply_delete(
        client, admin_token, session, run, store, monkeypatch, admin_user
    )
    if replaced:
        bucket, key = adapter.parse_uri(destination)
        fake.put(bucket, key, b"a new version")
    await storage_write_admission.pause_writes(session, None)
    await session.commit()
    deletes = _count_deletes(monkeypatch, adapter)
    try:
        if worker_pass:
            later = storage_cleanup._now() + timedelta(hours=2)
            monkeypatch.setattr(storage_cleanup, "_now", lambda: later)
            await storage_cleanup.reconcile_due()

        resp = await client.delete(f"/api/files/{trace.id}", headers=_auth(admin_token))

        assert resp.status_code == 409, resp.text
        assert deletes == []
        session.expire_all()
        await session.refresh(trace)
        assert trace.deleted_at is None
        assert trace.pending_storage_cleanup["uri"] == source_uri
        if replaced:
            assert _live(fake, destination, adapter) == b"a new version"
    finally:
        await storage_write_admission.allow_writes(session)
        await session.commit()


async def test_a_conflicting_destination_is_not_taken_for_an_absent_one(
    client, admin_token, session, run, store, monkeypatch, admin_user
):
    """Finding 1: the source is gone but the destination holds a different version than the move
    recorded. That is not "both confirmed absent": the record and the new object are kept."""
    adapter, fake = store
    trace, source_uri, destination = await _lost_reply_delete(
        client, admin_token, session, run, store, monkeypatch, admin_user
    )
    bucket, key = adapter.parse_uri(destination)
    fake.put(bucket, key, b"a new version")

    resp = await client.delete(f"/api/files/{trace.id}", headers=_auth(admin_token))

    assert resp.status_code == 502
    assert _live(fake, destination, adapter) == b"a new version"
    session.expire_all()
    await session.refresh(trace)
    assert trace.pending_storage_cleanup["uri"] == source_uri


# -- thirteenth review --------------------------------------------------------------------------


def _later(monkeypatch, hours=2):
    from datetime import timedelta

    from app.services import storage_cleanup

    later = storage_cleanup._now() + timedelta(hours=hours)
    monkeypatch.setattr(storage_cleanup, "_now", lambda: later)


@pytest.mark.parametrize("worker_pass", [False, True], ids=["deleted-at-once", "after-a-worker-pass"])
async def test_a_shared_source_record_survives_a_paused_worker_and_a_paused_delete(
    client, admin_token, session, run, store, monkeypatch, admin_user, worker_pass
):
    """Finding 1: another File names the moved File's old object. While storage writes are paused
    the worker settles nothing (not even "still referenced"), so a delete still sees the pending
    record and refuses with 409, deleting nothing. Once writes reopen the worker settles the record
    and the shared object stays."""
    from app.models.file import File
    from app.services import storage_cleanup, storage_write_admission

    adapter, fake = store
    trace = await _ready_trace(session, run, store)
    source_uri, destination = await _moved_with_pending_source(
        client, admin_token, session, trace, store, monkeypatch, admin_user
    )
    session.add(
        File(
            organization_id=admin_user.organization_id,
            gcs_uri=source_uri,
            storage_uri=source_uri,
            filename="shared.tsv",
            file_type="tsv",
            size_bytes=len(TRACE_ORIGINAL),
        )
    )
    await storage_write_admission.pause_writes(session, None)
    await session.commit()
    deletes = _count_deletes(monkeypatch, adapter)
    try:
        if worker_pass:
            _later(monkeypatch)
            await storage_cleanup.reconcile_due()
            session.expire_all()
            await session.refresh(trace)
            assert trace.pending_storage_cleanup["uri"] == source_uri

        resp = await client.delete(f"/api/files/{trace.id}", headers=_auth(admin_token))

        assert resp.status_code == 409, resp.text
        assert deletes == []
        assert _live(fake, destination, adapter) == TRACE_ORIGINAL
        session.expire_all()
        await session.refresh(trace)
        assert trace.deleted_at is None
        assert trace.pending_storage_cleanup["uri"] == source_uri
    finally:
        await storage_write_admission.allow_writes(session)
        await session.commit()

    _later(monkeypatch, hours=3)
    await storage_cleanup.reconcile_due()
    session.expire_all()
    await session.refresh(trace)
    assert trace.pending_storage_cleanup is None
    assert _live(fake, source_uri, adapter) == TRACE_ORIGINAL
    assert _live(fake, destination, adapter) == TRACE_ORIGINAL


@pytest.mark.parametrize("provider", ["reachable", "retired"])
async def test_deleting_a_file_whose_storage_was_torn_down_needs_no_storage(
    client, admin_token, session, run, store, monkeypatch, admin_user, provider
):
    """Finding 2: a move left its source pending, then a storage teardown removed both objects and
    marked the File ``storage_deleted``. Deleting the catalogue entry needs no storage (as on main):
    it succeeds without a storage call even when the provider is retired, and the pending record is
    left to its cleanup owner."""
    from sqlalchemy import text

    adapter, fake = store
    trace = await _ready_trace(session, run, store)
    source_uri, destination = await _moved_with_pending_source(
        client, admin_token, session, trace, store, monkeypatch, admin_user
    )
    await adapter.delete(source_uri)
    await adapter.delete(destination)
    await session.execute(text("UPDATE files SET storage_deleted = true WHERE id = :f").bindparams(f=trace.id))
    await session.commit()
    calls = []
    for name in ("delete", "delete_if_unchanged", "object_identity", "inspect_object"):
        original = getattr(adapter, name)

        async def watched(*args, _original=original, _name=name, **kwargs):
            calls.append(_name)
            if provider == "retired":
                raise ConnectionError("the provider is gone")
            return await _original(*args, **kwargs)

        monkeypatch.setattr(adapter, name, watched)

    resp = await client.delete(f"/api/files/{trace.id}", headers=_auth(admin_token))

    assert resp.status_code == 200, resp.text
    assert calls == []
    session.expire_all()
    await session.refresh(trace)
    assert trace.deleted_at is not None
    assert trace.pending_storage_cleanup["uri"] == source_uri


async def test_concurrent_deletes_of_one_file_act_once(session, run, store, monkeypatch, admin_user):
    """Finding 3: two deletes of one File wait on its lock. The one that goes second decides from
    the locked row, finds the File already deleted, and reports it missing: one storage delete and
    one audit entry."""
    import asyncio

    from sqlalchemy import func, select, text

    from app import database
    from app.models.audit_log import AuditLog
    from app.services.file_service import FileService

    adapter, _ = store
    trace = await _ready_trace(session, run, store)
    deletes = _count_deletes(monkeypatch, adapter)
    org_id, file_id = admin_user.organization_id, trace.id

    async def delete():
        async with database.async_session_factory() as s:
            deleted = await FileService.delete_file_record(s, file_id, org_id, admin_user.id)
            await s.commit()
            return deleted

    async with database.async_session_factory() as holder:
        await holder.execute(
            text("SELECT id FROM file_verifications WHERE file_id = :f FOR UPDATE").bindparams(f=file_id)
        )
        await holder.execute(text("SELECT id FROM files WHERE id = :f FOR UPDATE").bindparams(f=file_id))
        tasks = [asyncio.create_task(delete()), asyncio.create_task(delete())]
        for _ in range(200):
            # The activity view is a snapshot per transaction; refresh it for each look.
            await holder.execute(text("SELECT pg_stat_clear_snapshot()"))
            waiting = await holder.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                    "AND pid <> pg_backend_pid() AND datname = current_database() "
                    "AND (query ILIKE '%file_verifications%' OR query ILIKE '%FROM files%')"
                )
            )
            if waiting >= 2:
                break
            await asyncio.sleep(0.05)
        assert waiting >= 2
        await holder.rollback()
    results = await asyncio.gather(*tasks)

    assert sorted(results) == [False, True]
    assert deletes == ["delete"]
    audits = await session.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.entity_type == "file", AuditLog.entity_id == file_id, AuditLog.action == "delete"
        )
    )
    assert audits == 1


# -- review of b2245708 ---------------------------------------------------------------------------

_SIGNED = "https://storage.example/bk/obj?X-Signature=SECRETMARKER123"


def _fail_current_delete(monkeypatch, store, uri):
    """The provider client's delete of ``uri`` fails with text carrying a synthetic signed URL."""
    from tests.support.fake_gcs import FakeBlob

    adapter, fake = store
    bucket, key = adapter.parse_uri(uri)
    state = {"failing": True}
    if hasattr(fake, "delete_object"):
        original = fake.delete_object

        def delete_object(Bucket, Key, **kwargs):
            if state["failing"] and (Bucket, Key) == (bucket, key):
                raise ConnectionError(f"connection reset fetching {_SIGNED}")
            return original(Bucket=Bucket, Key=Key, **kwargs)

        monkeypatch.setattr(fake, "delete_object", delete_object)
    else:
        original_blob_delete = FakeBlob.delete

        def blob_delete(self, *args, **kwargs):
            if state["failing"] and (self.bucket_name, self.name) == (bucket, key):
                raise ConnectionError(f"connection reset fetching {_SIGNED}")
            return original_blob_delete(self, *args, **kwargs)

        monkeypatch.setattr(FakeBlob, "delete", blob_delete)
    return state


@pytest.mark.parametrize("pending", [False, True], ids=["not-moved", "moved-with-pending-source"])
async def test_a_failed_file_delete_logs_no_object_path_or_provider_text(
    client, admin_token, session, run, store, monkeypatch, admin_user, caplog, pending
):
    """The shared delete failure is logged with the operation, File ID, error type and retry
    guidance only: never the object path, the traceback or the provider's text. The response stays
    the safe 502 and a retry after storage recovers deletes once."""
    import logging

    from sqlalchemy import func, select

    from app.logging_config import JsonFormatter, RedactSecretsFilter
    from app.models.audit_log import AuditLog

    adapter, fake = store
    trace = await _ready_trace(session, run, store)
    if pending:
        await _moved_with_pending_source(client, admin_token, session, trace, store, monkeypatch, admin_user)
    current = trace.storage_uri
    _, key = adapter.parse_uri(current)
    state = _fail_current_delete(monkeypatch, store, current)

    with caplog.at_level(logging.DEBUG):
        resp = await client.delete(f"/api/files/{trace.id}", headers=_auth(admin_token))

    assert resp.status_code == 502
    assert "SECRETMARKER123" not in resp.text and key not in resp.text
    records = [r for r in caplog.records if r.name.startswith("bioaf")]
    for record in records:
        RedactSecretsFilter().filter(record)
        line = JsonFormatter().format(record)
        assert "SECRETMARKER123" not in line
        assert key not in line and current not in line
        assert "Traceback" not in line and '"exception"' not in line
    failure = next(r for r in records if r.name == "bioaf.file_service" and r.levelno == logging.ERROR)
    message = failure.getMessage()
    assert str(trace.id) in message and "error_type=ConnectionError" in message
    assert "delete" in message and "retry" in message.lower()

    state["failing"] = False
    again = await client.delete(f"/api/files/{trace.id}", headers=_auth(admin_token))

    assert again.status_code == 200, again.text
    assert _live(fake, current, adapter) is None
    audits = await session.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.entity_type == "file", AuditLog.entity_id == trace.id, AuditLog.action == "delete"
        )
    )
    assert audits == 1


@pytest.mark.parametrize("readiness", ["ready", "awaiting"])
async def test_a_kept_copy_whose_bytes_are_not_the_files_is_never_shown(
    client, admin_token, session, run, store, monkeypatch, admin_user, readiness
):
    """Round 10 item 7: the same flow, but the copy left at the destination holds other bytes (same size, this
    File's tags). Its digest contradicts the one recorded at registration: kept and pointed at, never shown."""
    adapter, fake = store
    if readiness == "ready":
        trace = await _ready_trace(session, run, store)
    else:
        trace = await _unready_trace(session, run, store, monkeypatch, _timed_out)
    other = await _experiment(session, admin_user, "Retry Target")
    destination = await _interrupted_copy(session, store, trace, other.id)
    tags = (await adapter.inspect_object(destination)).metadata or {}
    bucket, key = adapter.parse_uri(destination)
    fake.put(bucket, key, b"x" * len(TRACE_ORIGINAL), metadata=tags)
    await adapter.delete(trace.storage_uri)
    assert (await _link(client, admin_token, trace.id, other.id)).status_code == 200
    await session.refresh(trace)
    assert trace.storage_uri == destination
    content = await client.get(f"/api/files/{trace.id}/content", headers=_auth(admin_token))
    assert content.status_code == 409 and b"x" * len(TRACE_ORIGINAL) != content.content
