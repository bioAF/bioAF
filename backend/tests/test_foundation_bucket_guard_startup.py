"""The update itself enforces public-access prevention on the two GCP foundation buckets.

Bootstrap created the Terraform state and backup buckets outside Terraform's state, so no plan can
change them. An owned background job applies this one setting to the two recorded buckets after the
backend starts on the new release: no operator commands, and no delay to the backend serving.
Only the recorded names, only buckets proven to belong to this installation's project, only that
field, read back after, each cloud call on a bounded budget.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest

from app.adapters.storage import gcs_public_access
from app.models.storage_identity import StorageIdentity
from app.platform.platform_config_service import PlatformConfigService
from app.services import foundation_bucket_guard

PROJECT = "bioaf-blackbird"
NUMBER = "123456789012"
STATE = "bioaf-tfstate-bioaf-blackbird"
BACKUPS = "bioaf-backups-bioaf-blackbird"


async def _configure(session, **overrides):
    values = {
        "gcp_project_id": PROJECT,
        "terraform_initialized": "true",
        "terraform_state_bucket": STATE,
        "backups_bucket_name": BACKUPS,
        **overrides,
    }
    for key, value in values.items():
        if value is not None:
            await PlatformConfigService.set(session, key, value)
    await session.commit()


def _factory(session):
    @asynccontextmanager
    async def open_session():
        yield session

    return open_session


class _Iam:
    def __init__(self, value):
        self.public_access_prevention = value


class _Bucket:
    def __init__(self, name, value, *, project_number=NUMBER, sticky=False, patch_error=None):
        self.name = name
        self.project_number = project_number
        self.iam_configuration = _Iam(value)
        self.metageneration = 7
        self.sticky, self.patch_error = sticky, patch_error
        self.patched_with = None
        self.calls = []

    def reload(self, timeout=60, retry=None):
        self.calls.append(("reload", timeout, retry))

    def patch(self, if_metageneration_match=None, timeout=60, retry=None):
        self.calls.append(("patch", timeout, retry))
        if self.patch_error:
            raise self.patch_error
        self.patched_with = if_metageneration_match
        if self.sticky:
            self.iam_configuration.public_access_prevention = "inherited"


class _Client:
    def __init__(self, buckets):
        self.buckets = buckets
        self.asked = []
        self.calls = []

    def get_bucket(self, name, timeout=60, retry=None):
        self.asked.append(name)
        self.calls.append(("get_bucket", timeout, retry))
        if name not in self.buckets:
            raise LookupError(f"404 {name}")
        return self.buckets[name]


def _client(*buckets):
    return _Client({b.name: b for b in buckets})


@pytest.fixture(autouse=True)
def _fresh_reports():
    foundation_bucket_guard._reported.clear()
    yield
    foundation_bucket_guard._reported.clear()


@pytest.fixture
def gcp_live():
    """A live (non-simulated) GCP installation whose VM is in the recorded project."""
    with (
        patch.object(foundation_bucket_guard, "_simulated", return_value=False),
        patch.object(foundation_bucket_guard, "_vm_project", return_value=(PROJECT, NUMBER)),
    ):
        yield


async def _run(session, client):
    with patch.object(foundation_bucket_guard, "_storage_client", return_value=client):
        return await foundation_bucket_guard.reconcile(_factory(session))


@pytest.mark.asyncio
async def test_inherited_foundation_buckets_are_enforced_and_read_back(session, gcp_live):
    await _configure(session)
    state, backups = _Bucket(STATE, "inherited"), _Bucket(BACKUPS, "inherited")
    client = _client(state, backups)
    results = await _run(session, client)
    assert results == {STATE: "enforced", BACKUPS: "enforced"}
    for bucket in (state, backups):
        assert bucket.iam_configuration.public_access_prevention == "enforced"
        # Only if the bucket has not changed since it was read.
        assert bucket.patched_with == 7
    assert client.asked == [STATE, BACKUPS]


@pytest.mark.asyncio
async def test_already_enforced_buckets_are_not_patched(session, gcp_live):
    await _configure(session)
    state, backups = _Bucket(STATE, "enforced"), _Bucket(BACKUPS, "enforced")
    results = await _run(session, _client(state, backups))
    assert results == {STATE: "already_enforced", BACKUPS: "already_enforced"}
    assert state.patched_with is None and backups.patched_with is None


@pytest.mark.asyncio
async def test_a_setting_that_does_not_read_back_is_reported_as_a_failure(session, gcp_live):
    await _configure(session)
    state, backups = _Bucket(STATE, "inherited", sticky=True), _Bucket(BACKUPS, "inherited")
    results = await _run(session, _client(state, backups))
    assert results[STATE].startswith("failed")
    # One bucket's failure does not stop the other.
    assert results[BACKUPS] == "enforced"


@pytest.mark.asyncio
async def test_an_api_error_on_one_bucket_is_reported_and_the_other_still_enforced(session, gcp_live):
    await _configure(session)
    state = _Bucket(STATE, "inherited", patch_error=RuntimeError("403 storage.buckets.update"))
    backups = _Bucket(BACKUPS, "inherited")
    results = await _run(session, _client(state, backups))
    assert results[STATE].startswith("failed") and "403" in results[STATE]
    assert results[BACKUPS] == "enforced"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"terraform_initialized": "false"},
        {"cloud_provider": "aws"},
        {"terraform_state_bucket": "", "backups_bucket_name": ""},
    ],
)
async def test_nothing_is_touched_unless_this_is_an_initialized_gcp_installation(session, gcp_live, overrides):
    await _configure(session, **overrides)
    client = _client(_Bucket(STATE, "inherited"), _Bucket(BACKUPS, "inherited"))
    assert await _run(session, client) == {}
    assert client.asked == []


@pytest.mark.asyncio
async def test_a_recorded_name_outside_bioaf_buckets_is_refused_not_touched(session, gcp_live):
    await _configure(session, backups_bucket_name="someone-elses-bucket")
    other = _Bucket("someone-elses-bucket", "inherited")
    client = _client(_Bucket(STATE, "inherited"), other)
    results = await _run(session, client)
    assert results[STATE] == "enforced"
    assert results["someone-elses-bucket"].startswith("refused")
    assert "someone-elses-bucket" not in client.asked


@pytest.mark.asyncio
async def test_a_simulated_installation_makes_no_cloud_calls(session):
    await _configure(session)
    with (
        patch.object(foundation_bucket_guard, "_simulated", return_value=True),
        patch.object(foundation_bucket_guard, "_vm_project", side_effect=AssertionError("metadata call")),
        patch.object(foundation_bucket_guard, "_storage_client", side_effect=AssertionError("cloud call")),
    ):
        assert await foundation_bucket_guard.reconcile(_factory(session)) == {}


# -- Ownership: a bucket is changed only when it provably belongs to this installation's project --


@pytest.mark.asyncio
async def test_a_bucket_owned_by_another_project_is_refused_and_not_patched(session, gcp_live):
    await _configure(session)
    foreign = _Bucket(STATE, "inherited", project_number="999999999999")
    backups = _Bucket(BACKUPS, "inherited")
    results = await _run(session, _client(foreign, backups))
    assert results[STATE].startswith("refused") and "999999999999" in results[STATE]
    assert foreign.patched_with is None
    assert foreign.iam_configuration.public_access_prevention == "inherited"
    assert results[BACKUPS] == "enforced"


@pytest.mark.asyncio
async def test_a_bucket_whose_owner_is_not_reported_is_refused(session, gcp_live):
    await _configure(session)
    unknown = _Bucket(STATE, "inherited", project_number=None)
    results = await _run(session, _client(unknown, _Bucket(BACKUPS, "inherited")))
    assert results[STATE].startswith("refused")
    assert unknown.patched_with is None


@pytest.mark.asyncio
async def test_with_no_independent_owner_nothing_is_touched(session):
    """Metadata unavailable and no owner recorded for the application buckets: refuse both."""
    await _configure(session)
    client = _client(_Bucket(STATE, "inherited"), _Bucket(BACKUPS, "inherited"))
    with (
        patch.object(foundation_bucket_guard, "_simulated", return_value=False),
        patch.object(foundation_bucket_guard, "_vm_project", return_value=None),
    ):
        results = await _run(session, client)
    assert set(results) == {STATE, BACKUPS}
    assert all(r.startswith("refused") for r in results.values())
    assert client.asked == []


@pytest.mark.asyncio
async def test_a_vm_in_a_different_project_than_recorded_is_not_an_owner(session):
    await _configure(session)
    client = _client(_Bucket(STATE, "inherited"), _Bucket(BACKUPS, "inherited"))
    with (
        patch.object(foundation_bucket_guard, "_simulated", return_value=False),
        patch.object(foundation_bucket_guard, "_vm_project", return_value=("another-project", NUMBER)),
    ):
        results = await _run(session, client)
    assert all(r.startswith("refused") for r in results.values())
    assert client.asked == []


@pytest.mark.asyncio
async def test_the_recorded_application_bucket_owner_alone_is_enough(session):
    await _configure(session)
    session.add(StorageIdentity(store="raw", bucket_name="bioaf-raw-x", owner=NUMBER, marker="m", basis="discovered"))
    await session.commit()
    client = _client(_Bucket(STATE, "inherited"), _Bucket(BACKUPS, "inherited"))
    with (
        patch.object(foundation_bucket_guard, "_simulated", return_value=False),
        patch.object(foundation_bucket_guard, "_vm_project", return_value=None),
    ):
        results = await _run(session, client)
    assert results == {STATE: "enforced", BACKUPS: "enforced"}


@pytest.mark.asyncio
async def test_owners_that_disagree_refuse_everything(session, gcp_live):
    await _configure(session)
    session.add(
        StorageIdentity(store="raw", bucket_name="bioaf-raw-x", owner="555555555555", marker="m", basis="discovered")
    )
    await session.commit()
    client = _client(_Bucket(STATE, "inherited"), _Bucket(BACKUPS, "inherited"))
    results = await _run(session, client)
    assert all(r.startswith("refused") for r in results.values())
    assert client.asked == []


# -- Budgets and scheduling: optional hardening never holds up the backend --


def test_every_cloud_call_carries_a_bounded_timeout_and_retry():
    bucket = _Bucket(STATE, "inherited")
    client = _client(bucket)
    assert gcs_public_access.enforce_public_access_prevention(client, STATE, NUMBER) == "enforced"
    calls = client.calls + bucket.calls
    assert [c[0] for c in calls] == ["get_bucket", "patch", "reload"]
    for _name, timeout, retry in calls:
        assert timeout == gcs_public_access.REQUEST_TIMEOUT_SECONDS <= 10
        assert retry is not None and retry.timeout == gcs_public_access.RETRY_BUDGET_SECONDS <= 20


def test_the_vm_metadata_read_is_bounded():
    seen = {}

    def fake_urlopen(request, timeout):
        seen["timeout"] = timeout
        raise OSError("no metadata server")

    with patch.object(gcs_public_access.urllib.request, "urlopen", side_effect=fake_urlopen):
        assert gcs_public_access.vm_project() is None
    assert seen["timeout"] <= 2


def test_the_guard_is_not_a_startup_step():
    from app.startup import NORMAL_STEPS

    assert "foundation_bucket_guard" not in {s.name for s in NORMAL_STEPS}


def test_the_guard_runs_as_an_owned_background_job_soon_after_start():
    from app.tasks.jobs import PERIODIC_JOBS

    [job] = [j for j in PERIODIC_JOBS if j.role == "foundation-bucket-guard"]
    assert job.first_delay <= 60
    assert job.interval >= 60 * 60


@pytest.mark.asyncio
async def test_a_failure_stays_visible_on_every_pass_and_success_is_reported_once(session, gcp_live, caplog):
    await _configure(session)
    caplog.set_level(logging.INFO, logger="bioaf.services.foundation_bucket_guard")
    for _ in range(2):
        failing = _Bucket(STATE, "inherited", patch_error=RuntimeError("503"))
        await _run(session, _client(failing, _Bucket(BACKUPS, "enforced")))
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and STATE in r.getMessage()]
    infos = [r for r in caplog.records if r.levelno == logging.INFO and BACKUPS in r.getMessage()]
    assert len(warnings) == 2
    assert len(infos) == 1
