"""Each Environment image build reads its own source archive and writes its own image.

The build service uploads a source archive and submits a build that fetches it later. These tests
drive ``EnvironmentBuildService.build_version`` on both clouds through the real Cloud Build and
CodeBuild providers (their SDK calls captured) and an in-memory object store, then let every
provider "fetch" only after all submissions: each must find its own archive, and no archive may
have changed under an earlier submission.
"""

from __future__ import annotations

import hashlib
import io
import tarfile
from dataclasses import dataclass, field
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import text

import app.platform.cloud_provider as cp
from app.models.environment import Environment
from app.models.environment_version import EnvironmentVersion
from app.models.organization import Organization
from app.services.environment_build_service import EnvironmentBuildService

WORKING = {"gcp": "bioaf-working-gcp", "aws": "bioaf-working-aws"}
SCHEME = {"gcp": "gs", "aws": "s3"}


async def _seed(session, **kv: str) -> None:
    for k, v in kv.items():
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"k": k, "v": v},
        )
    await session.commit()


@dataclass
class Store:
    """An object store whose contents can be read back after the fact."""

    scheme: str
    objects: dict[str, bytes] = field(default_factory=dict)
    fail_with: BaseException | None = None
    store_before_failing: bool = False

    def adapter(self):
        storage = MagicMock()
        storage.build_uri.side_effect = lambda bucket, key: f"{self.scheme}://{bucket}/{key.lstrip('/')}"
        storage.pipeline_runtime_layer.return_value = "RUN true\n"

        async def upload(uri, body, content_type=None):
            if self.fail_with is not None and not self.store_before_failing:
                raise self.fail_with
            self.objects[uri] = body.getvalue()
            if self.fail_with is not None:
                raise self.fail_with

        storage.upload_file = AsyncMock(side_effect=upload)
        return storage


@dataclass
class Submission:
    context_uri: str
    image_uri: str


class Cloud:
    """One installation: its config, its object store and what its builder was asked to do."""

    def __init__(self, name: str):
        self.name = name
        self.store = Store(SCHEME[name])
        self.submissions: list[Submission] = []
        self.repositories: list[str] = []

    def patches(self):
        from app.adapters.image_build.aws import CodeBuildImageBuildProvider
        from app.adapters.image_registry.aws import EcrImageRegistryProvider

        storage = self.store.adapter()
        common = [patch("app.adapters.registry.get_storage_adapter", return_value=storage)]
        if self.name == "aws":
            codebuild, ecr = MagicMock(), MagicMock()

            def start_build(**kwargs):
                env = {e["name"]: e["value"] for e in kwargs["environmentVariablesOverride"]}
                self.submissions.append(Submission(env["CONTEXT_URI"], env["IMAGE_URI"]))
                return {"build": {"id": f"bioaf-image-build:run-{len(self.submissions)}"}}

            codebuild.start_build.side_effect = start_build
            ecr.create_repository.side_effect = lambda repositoryName: self.repositories.append(repositoryName)
            return [
                *common,
                patch.object(CodeBuildImageBuildProvider, "_client", return_value=codebuild),
                patch.object(EcrImageRegistryProvider, "_client", return_value=ecr),
            ]

        def authorized_request(credentials, method, url, body=None):
            if method == "POST" and url.endswith("/builds"):
                source = body["source"]["storageSource"]
                self.submissions.append(Submission(f"gs://{source['bucket']}/{source['object']}", body["images"][0]))
                return {"metadata": {"build": {"id": f"gcp-build-{len(self.submissions)}"}}}
            return {}

        return [
            *common,
            patch("app.services.notebook_image_service._get_credentials", AsyncMock(return_value=MagicMock())),
            patch("app.adapters.image_build.gcp.authorized_request", side_effect=authorized_request),
            patch("app.adapters.image_registry.gcp.authorized_request", side_effect=authorized_request),
        ]

    def archive(self, uri: str) -> dict[str, bytes]:
        with tarfile.open(fileobj=io.BytesIO(self.store.objects[uri]), mode="r:gz") as tar:
            return {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}


@pytest_asyncio.fixture(params=["gcp", "aws"])
async def cloud(request, session):
    name = request.param
    if name == "aws":
        await _seed(
            session,
            cloud_provider="aws",
            aws_account_id="043671579834",
            aws_region="us-west-1",
            aws_codebuild_project="bioaf-image-build",
            working_bucket_name=WORKING["aws"],
        )
        await cp.load_resolved_backends(session)
    else:
        await _seed(
            session,
            gcp_project_id="bioaf-test",
            gcp_region="us-central1",
            gcp_service_account_email="sa@bioaf-test.iam.gserviceaccount.com",
            working_bucket_name=WORKING["gcp"],
        )
    try:
        yield Cloud(name)
    finally:
        cp.reset_resolved_backends()


def _definition(tag: str) -> str:
    return f"name: env-{tag}\nchannels:\n  - conda-forge\ndependencies:\n  - python=3.12\n# {tag}\n"


async def _pipeline_env(session, org_id: int, user_id: int, name: str, tag: str):
    env = Environment(
        name=name, organization_id=org_id, created_by_user_id=user_id, environment_type="pipeline", visibility="team"
    )
    session.add(env)
    await session.flush()
    version = await _version(session, env, user_id, version_number=1, build_number=1, tag=tag)
    return env, version


async def _version(session, env, user_id: int, *, version_number: int, build_number: int, tag: str):
    version = EnvironmentVersion(
        environment_id=env.id,
        version_number=version_number,
        build_number=build_number,
        status="draft",
        definition_format="conda",
        definition_content=_definition(tag),
        created_by_user_id=user_id,
    )
    session.add(version)
    await session.flush()
    return version


async def _second_org(session) -> int:
    org = Organization(name="Other Org", setup_complete=True)
    session.add(org)
    await session.flush()
    return org.id


async def _build(session, org_id: int, user_id: int, env, version) -> str:
    return await EnvironmentBuildService.build_version(session, org_id, user_id, env.id, version.id)


@pytest.mark.asyncio
async def test_every_submission_reads_its_own_archive_after_all_uploads(session, admin_user, cloud):
    org_a, user = admin_user.organization_id, admin_user.id
    org_b = await _second_org(session)
    env_a, v_a = await _pipeline_env(session, org_a, user, "QA Env", "a")
    env_a2, v_a2 = await _pipeline_env(session, org_a, user, "qa_env", "a2")
    env_b, v_b = await _pipeline_env(session, org_b, user, "QA Env", "b")

    expected: list[tuple[str, str]] = []  # (definition the submission must read, owner path prefix)
    snapshots: list[dict[str, bytes]] = []
    patches = cloud.patches()
    for p in patches:
        p.start()
    try:
        for org_id, env, version in ((org_a, env_a, v_a), (org_a, env_a2, v_a2), (org_b, env_b, v_b)):
            await _build(session, org_id, user, env, version)
            expected.append((version.definition_content, f"builds/environments/{org_id}/{env.id}/{version.id}/v1.1/"))
            snapshots.append(dict(cloud.store.objects))
        # A rebuild: a new version row with the next build number.
        rebuild = await _version(session, env_a, user, version_number=1, build_number=2, tag="a-rebuild")
        await _build(session, org_a, user, env_a, rebuild)
        expected.append((rebuild.definition_content, f"builds/environments/{org_a}/{env_a.id}/{rebuild.id}/v1.2/"))
        snapshots.append(dict(cloud.store.objects))
        # A retry of a failed build: the same row and build number, a new attempt.
        v_b.status = "failed"
        await session.flush()
        await _build(session, org_b, user, env_b, v_b)
        expected.append((v_b.definition_content, f"builds/environments/{org_b}/{env_b.id}/{v_b.id}/v1.1/"))
    finally:
        for p in reversed(patches):
            p.stop()

    uris = [s.context_uri for s in cloud.submissions]
    assert len(uris) == 5 and len(set(uris)) == 5
    bucket_root = f"{SCHEME[cloud.name]}://{WORKING[cloud.name]}/"
    for submission, (definition, owner) in zip(cloud.submissions, expected, strict=True):
        # Every provider fetches only now, after every later upload.
        assert submission.context_uri.startswith(bucket_root + owner)
        assert submission.context_uri.endswith("/source.tar.gz")
        assert cloud.archive(submission.context_uri)["environment.yml"] == definition.encode()
    # No upload replaced an object an earlier submission depends on.
    for snapshot in snapshots:
        for uri, data in snapshot.items():
            assert hashlib.sha256(cloud.store.objects[uri]).digest() == hashlib.sha256(data).digest()


@pytest.mark.asyncio
async def test_a_retried_upload_never_reuses_an_earlier_attempts_key(session, admin_user, cloud):
    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "Retry Env", "r")
    patches = cloud.patches()
    for p in patches:
        p.start()
    try:
        await _build(session, admin_user.organization_id, admin_user.id, env, version)
        version.status = "failed"
        await session.flush()
        await _build(session, admin_user.organization_id, admin_user.id, env, version)
    finally:
        for p in reversed(patches):
            p.stop()
    first, second = (s.context_uri for s in cloud.submissions)
    assert first != second
    assert first in cloud.store.objects and second in cloud.store.objects


@pytest.mark.parametrize("failure", ["denied", "lost_reply", "paused"])
@pytest.mark.asyncio
async def test_an_unconfirmed_upload_is_never_submitted(session, admin_user, cloud, failure):
    from app.services import storage_write_admission

    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "Unconfirmed Env", "u")
    if failure == "denied":
        cloud.store.fail_with = PermissionError("403 denied")
    elif failure == "lost_reply":
        cloud.store.fail_with, cloud.store.store_before_failing = TimeoutError("reply lost"), True
    patches = cloud.patches()
    if failure == "paused":
        patches.append(patch.object(storage_write_admission, "_paused_now", AsyncMock(return_value=True)))
    for p in patches:
        p.start()
    try:
        with pytest.raises(Exception):
            await _build(session, admin_user.organization_id, admin_user.id, env, version)
    finally:
        for p in reversed(patches):
            p.stop()
    assert cloud.submissions == []
    await session.refresh(version)
    assert version.status == "draft" and version.build_id is None
    # An object a lost reply may have written is left for reconciliation, never deleted here.
    assert len(cloud.store.objects) == (1 if failure == "lost_reply" else 0)


# -- the registry destination ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_builds_of_different_versions_never_target_the_same_image(session, admin_user, cloud):
    """Equal names in two Organizations, names that normalize alike in one, and a rebuild each push
    to their own image, so no build can replace another version's image, however late it pushes."""
    org_a, user = admin_user.organization_id, admin_user.id
    org_b = await _second_org(session)
    env_a, v_a = await _pipeline_env(session, org_a, user, "QA Env", "a")
    env_a2, v_a2 = await _pipeline_env(session, org_a, user, "qa_env", "a2")
    env_b, v_b = await _pipeline_env(session, org_b, user, "QA Env", "b")
    patches = cloud.patches()
    for p in patches:
        p.start()
    try:
        for org_id, env, version in ((org_a, env_a, v_a), (org_a, env_a2, v_a2), (org_b, env_b, v_b)):
            await _build(session, org_id, user, env, version)
        rebuild = await _version(session, env_a, user, version_number=1, build_number=2, tag="a-rebuild")
        await _build(session, org_a, user, env_a, rebuild)
    finally:
        for p in reversed(patches):
            p.stop()

    images = [s.image_uri for s in cloud.submissions]
    assert len(set(images)) == 4
    for version in (v_a, v_a2, v_b, rebuild):
        await session.refresh(version)
    assert [v.image_uri for v in (v_a, v_a2, v_b, rebuild)] == images
    # Each image names its Organization and Environment; the tag stays v<version>.<build>.
    for (org_id, env), uri in zip(((org_a, env_a), (org_a, env_a2), (org_b, env_b), (org_a, env_a)), images):
        name, tag = uri.rsplit("/", 1)[1].rsplit(":", 1)
        assert f"org{org_id}-env{env.id}-" in name
    import re

    tags = [uri.rsplit(":", 1)[1] for uri in images]
    assert [t.split("-", 1)[0] for t in tags] == ["v1.1", "v1.1", "v1.1", "v1.2"]
    assert all(re.fullmatch(r"v1\.[12]-[0-9a-f]{32}", t) for t in tags)
    if cloud.name == "aws":
        # One ECR repository per image, inside the CodeBuild role's bioaf-* push scope.
        assert all(r.startswith("bioaf-env-org") for r in cloud.repositories)
        assert len(set(cloud.repositories)) == 3


@pytest.mark.asyncio
async def test_a_published_version_keeps_its_recorded_image_after_a_rebuild(session, admin_user, cloud):
    env, published = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "Old Env", "old")
    legacy = (
        "043671579834.dkr.ecr.us-west-1.amazonaws.com/bioaf-env-old-env:v1.1"
        if cloud.name == "aws"
        else "us-central1-docker.pkg.dev/bioaf-test/bioaf-images/old-env:v1.1"
    )
    published.status, published.image_uri, published.build_id = "ready", legacy, "earlier-build"
    await session.flush()
    rebuild = await _version(session, env, admin_user.id, version_number=1, build_number=2, tag="new")
    patches = cloud.patches()
    for p in patches:
        p.start()
    try:
        await _build(session, admin_user.organization_id, admin_user.id, env, rebuild)
    finally:
        for p in reversed(patches):
            p.stop()
    await session.refresh(published)
    await session.refresh(rebuild)
    assert published.image_uri == legacy and published.status == "ready"
    assert rebuild.image_uri != legacy and ":v1.2-" in rebuild.image_uri


@pytest.mark.asyncio
async def test_a_slow_registry_or_builder_does_not_block_the_event_loop(session, admin_user, cloud):
    import asyncio
    import time

    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "Slow Env", "s")
    patches = cloud.patches()
    for p in patches:
        p.start()
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    from app.adapters.image_build import get_image_build_provider
    from app.adapters.image_registry import get_image_registry_provider

    builder, registry = type(get_image_build_provider()), type(get_image_registry_provider())
    real_submit, real_ensure = builder.submit_build, registry.ensure_repository

    def slow_submit(self, *a, **k):
        time.sleep(0.3)
        return real_submit(self, *a, **k)

    def slow_ensure(self, *a, **k):
        time.sleep(0.3)
        return real_ensure(self, *a, **k)

    task = asyncio.create_task(ticker())
    try:
        with (
            patch.object(builder, "submit_build", slow_submit),
            patch.object(registry, "ensure_repository", slow_ensure),
        ):
            await _build(session, admin_user.organization_id, admin_user.id, env, version)
    finally:
        task.cancel()
        for p in reversed(patches):
            p.stop()
    # 0.6 s of blocking SDK work; the loop kept turning throughout.
    assert ticks >= 30, ticks


# -- concurrent admission and stale provider results (step 08 review, P1) ----------------------------------


@pytest.mark.asyncio
async def test_two_requests_to_build_one_version_submit_one_build(session, admin_user, cloud, db_engine):
    import asyncio
    import time

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.adapters.image_build import get_image_build_provider
    from app.exceptions import StateError

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    org, user = admin_user.organization_id, admin_user.id
    env, version = await _pipeline_env(session, org, user, "Race Env", "race")
    await session.commit()
    patches = cloud.patches()
    for p in patches:
        p.start()
    builder = type(get_image_build_provider())
    real_submit = builder.submit_build

    def slow_submit(self, *a, **k):
        time.sleep(0.3)  # both requests are in flight together
        return real_submit(self, *a, **k)

    async def request() -> str:
        async with factory() as own:
            try:
                await EnvironmentBuildService.build_version(own, org, user, env.id, version.id)
                await own.commit()
                return "submitted"
            except StateError:
                await own.rollback()
                return "refused"

    try:
        with patch.object(builder, "submit_build", slow_submit):
            outcomes = await asyncio.gather(request(), request())
    finally:
        for p in reversed(patches):
            p.stop()
    assert sorted(outcomes) == ["refused", "submitted"]
    assert len(cloud.submissions) == 1
    async with factory() as check:
        row = await check.get(EnvironmentVersion, version.id)
        assert row.status == "building"
        assert row.image_uri == cloud.submissions[0].image_uri


@pytest.mark.parametrize("provider_status", ["SUCCESS", "FAILURE"])
@pytest.mark.asyncio
async def test_a_result_for_a_build_the_version_no_longer_records_changes_nothing(
    session, admin_user, cloud, db_engine, provider_status
):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "Stale Env", "stale")
    version.status, version.build_id, version.image_uri = "building", "build-1", "registry.example/x:v1.1-a"
    await session.commit()

    async def provider_reports(_session, build_id):
        # While the provider is being asked about build-1, the version moves on to build-2.
        async with factory() as other:
            row = await other.get(EnvironmentVersion, version.id)
            row.build_id, row.image_uri = "build-2", "registry.example/x:v1.1-b"
            await other.commit()
        return provider_status

    deferred = MagicMock()
    patches = cloud.patches()
    patches += [
        patch("app.services.notebook_image_service.check_build_status", side_effect=provider_reports),
        patch("app.services.environment_build_service.defer_event", deferred),
    ]
    for p in patches:
        p.start()
    try:
        async with factory() as poller:
            changed = await EnvironmentBuildService.poll_in_progress_builds(poller)
            await poller.commit()
    finally:
        for p in reversed(patches):
            p.stop()
    assert changed == 0
    deferred.assert_not_called()
    async with factory() as check:
        row = await check.get(EnvironmentVersion, version.id)
        assert (row.status, row.build_id) == ("building", "build-2")


@pytest.mark.asyncio
async def test_a_result_for_the_recorded_build_is_still_applied(session, admin_user, cloud, db_engine):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "Current Env", "cur")
    version.status, version.build_id, version.image_uri = "building", "build-1", "registry.example/x:v1.1-a"
    await session.commit()
    deferred = MagicMock()
    patches = cloud.patches()
    patches += [
        patch("app.services.notebook_image_service.check_build_status", AsyncMock(return_value="SUCCESS")),
        patch("app.services.environment_build_service.defer_event", deferred),
    ]
    for p in patches:
        p.start()
    try:
        async with factory() as poller:
            changed = await EnvironmentBuildService.poll_in_progress_builds(poller)
            await poller.commit()
    finally:
        for p in reversed(patches):
            p.stop()
    assert changed == 1
    assert deferred.call_count == 1
    async with factory() as check:
        assert (await check.get(EnvironmentVersion, version.id)).status == "ready"


@pytest.mark.asyncio
async def test_a_slow_status_read_does_not_block_the_event_loop(session, admin_user, cloud):
    import asyncio
    import time

    from app.adapters.image_build import get_image_build_provider

    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "Poll Env", "p")
    version.status, version.build_id = "building", "build-1"
    await session.flush()
    patches = cloud.patches()
    for p in patches:
        p.start()
    builder = type(get_image_build_provider())
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    def slow_status(self, *a, **k):
        time.sleep(0.4)
        return "WORKING"

    task = asyncio.create_task(ticker())
    try:
        with patch.object(builder, "check_build_status", slow_status):
            await EnvironmentBuildService.poll_in_progress_builds(session)
    finally:
        task.cancel()
        for p in reversed(patches):
            p.stop()
    assert ticks >= 20, ticks


# -- uncertain submission outcomes (step 08 review, P2) ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_lost_submission_reply_leaves_the_version_retryable_without_reuse(session, admin_user, cloud, caplog):
    """The provider accepted the build but its reply was lost: the version stays draft (bioAF cannot
    know), the attempt is logged so an operator can find the provider's build, and a retry gets its
    own archive and image tag, so the orphaned build can never be taken for the retry's."""
    import logging

    from app.adapters.image_build import get_image_build_provider

    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "Lost Env", "lost")
    patches = cloud.patches()
    for p in patches:
        p.start()
    builder = type(get_image_build_provider())
    real_submit = builder.submit_build

    def accepted_then_lost(self, *a, **k):
        real_submit(self, *a, **k)  # the provider has the build
        raise TimeoutError("reply lost")

    try:
        with caplog.at_level(logging.INFO, logger="bioaf.environment_build"):
            with patch.object(builder, "submit_build", accepted_then_lost), pytest.raises(TimeoutError):
                await _build(session, admin_user.organization_id, admin_user.id, env, version)
        await session.refresh(version)
        assert (version.status, version.build_id, version.image_uri) == ("draft", None, None)
        orphan = cloud.submissions[0]
        assert any(orphan.context_uri in r.getMessage() and orphan.image_uri in r.getMessage() for r in caplog.records)
        await _build(session, admin_user.organization_id, admin_user.id, env, version)
    finally:
        for p in reversed(patches):
            p.stop()
    retry = cloud.submissions[1]
    assert retry.context_uri != orphan.context_uri and retry.image_uri != orphan.image_uri
    assert version.image_uri == retry.image_uri


@pytest.mark.asyncio
async def test_a_failed_commit_after_submission_leaves_a_retryable_draft(
    client, session, admin_user, admin_token, cloud, db_engine
):
    """The build was submitted, then the request's commit failed: the client gets the plain message,
    nothing is recorded, and Build again submits a separate attempt."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "Commit Env", "commit")
    await session.commit()
    patches = cloud.patches()
    for p in patches:
        p.start()
    url = f"/api/v1/environments/{env.id}/versions/{version.id}/build"
    headers = {"Authorization": f"Bearer {admin_token}"}
    try:
        with patch.object(AsyncSession, "commit", AsyncMock(side_effect=ConnectionError("commit lost"))):
            failed = await client.post(url, headers=headers)
        retried = await client.post(url, headers=headers)
    finally:
        for p in reversed(patches):
            p.stop()
    assert failed.status_code == 500
    assert "commit lost" not in failed.text
    assert retried.status_code == 200, retried.text
    assert len(cloud.submissions) == 2
    first, second = cloud.submissions
    assert first.context_uri != second.context_uri and first.image_uri != second.image_uri
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as check:
        row = await check.get(EnvironmentVersion, version.id)
        assert (row.status, row.image_uri) == ("building", second.image_uri)


# -- name length (step 08 review, P2) ------------------------------------------------------------------------

# Docker refuses a repository path (the reference without the registry host and tag) over 255
# characters. These are the longest names that fit before step 08 on each test installation:
# "bioaf-test/bioaf-images/" + 231 on GCP, "bioaf-env-" + 245 on AWS.
LONGEST_EARLIER_NAME = {"gcp": 231, "aws": 245}


@pytest.mark.parametrize("extra", [0, 40])
@pytest.mark.asyncio
async def test_a_long_environment_name_still_builds_to_a_valid_unique_image(session, admin_user, cloud, extra):
    # Environment.name holds at most 255 characters: the longest name a user can create.
    length = min(LONGEST_EARLIER_NAME[cloud.name] + extra, 255)
    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "n" * length, "long")
    other, other_version = await _pipeline_env(
        session, admin_user.organization_id, admin_user.id, "n" * (length - 1) + "m", "long2"
    )
    patches = cloud.patches()
    for p in patches:
        p.start()
    try:
        await _build(session, admin_user.organization_id, admin_user.id, env, version)
        await _build(session, admin_user.organization_id, admin_user.id, other, other_version)
    finally:
        for p in reversed(patches):
            p.stop()
    for submission, owner in zip(cloud.submissions, (env, other)):
        repository = submission.image_uri.rsplit(":", 1)[0].split("/", 1)[1]
        assert len(repository) <= 255, (len(repository), repository)
        assert f"org{admin_user.organization_id}-env{owner.id}-" in repository
    assert cloud.submissions[0].image_uri.rsplit(":", 1)[0] != cloud.submissions[1].image_uri.rsplit(":", 1)[0]
    if cloud.name == "aws":
        assert all(len(r) <= 255 for r in cloud.repositories)


# -- a build without a provider ID (step 08 review, P2) ------------------------------------------------------


@pytest.mark.parametrize("returned", ["", None])
@pytest.mark.asyncio
async def test_a_submission_without_a_build_id_is_not_recorded_as_building(session, admin_user, cloud, returned):
    from app.adapters.image_build import get_image_build_provider

    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "No Id Env", "noid")
    patches = cloud.patches()
    for p in patches:
        p.start()
    builder = type(get_image_build_provider())
    try:
        with patch.object(builder, "submit_build", lambda self, *a, **k: returned), pytest.raises(RuntimeError):
            await _build(session, admin_user.organization_id, admin_user.id, env, version)
    finally:
        for p in reversed(patches):
            p.stop()
    await session.refresh(version)
    assert (version.status, version.build_id) == ("draft", None)


@pytest.mark.asyncio
async def test_a_version_left_building_without_a_build_id_is_released_for_retry(session, admin_user, cloud):
    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "Stuck Env", "stuck")
    version.status, version.build_id = "building", None
    await session.flush()
    deferred = MagicMock()
    patches = cloud.patches()
    patches += [
        patch("app.services.notebook_image_service.check_build_status", AsyncMock(side_effect=AssertionError)),
        patch("app.services.environment_build_service.defer_event", deferred),
    ]
    for p in patches:
        p.start()
    try:
        changed = await EnvironmentBuildService.poll_in_progress_builds(session)
        await session.refresh(version)
        assert (changed, version.status) == (1, "failed")
        deferred.assert_not_called()
        await _build(session, admin_user.organization_id, admin_user.id, env, version)  # retry is admitted
    finally:
        for p in reversed(patches):
            p.stop()
    assert version.status == "building" and version.build_id


# -- bounded locks and provider calls (step 08 review, P2) ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_second_build_request_is_refused_at_once_not_queued_behind_the_first(
    session, admin_user, cloud, db_engine
):
    import asyncio
    import time

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.adapters.image_build import get_image_build_provider
    from app.exceptions import StateError

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    org, user = admin_user.organization_id, admin_user.id
    env, version = await _pipeline_env(session, org, user, "Nowait Env", "nw")
    await session.commit()
    patches = cloud.patches()
    for p in patches:
        p.start()
    builder = type(get_image_build_provider())
    real_submit = builder.submit_build
    submitting = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_submit(self, *a, **k):
        loop.call_soon_threadsafe(submitting.set)
        time.sleep(2)
        return real_submit(self, *a, **k)

    async def first():
        async with factory() as own:
            await EnvironmentBuildService.build_version(own, org, user, env.id, version.id)
            await own.commit()

    async def second() -> float:
        await submitting.wait()
        started = time.monotonic()
        async with factory() as own:
            with pytest.raises(StateError):
                await EnvironmentBuildService.build_version(own, org, user, env.id, version.id)
        return time.monotonic() - started

    try:
        with patch.object(builder, "submit_build", slow_submit):
            _, waited = await asyncio.gather(first(), second())
    finally:
        for p in reversed(patches):
            p.stop()
    assert waited < 1.0, waited
    assert len(cloud.submissions) == 1


@pytest.mark.asyncio
async def test_the_poller_skips_a_version_whose_build_is_being_started(session, admin_user, cloud, db_engine):
    from sqlalchemy import select as sa_select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "Locked Env", "lk")
    version.status, version.build_id = "building", "build-1"
    await session.commit()
    patches = cloud.patches()
    patches.append(patch("app.services.notebook_image_service.check_build_status", AsyncMock(return_value="SUCCESS")))
    for p in patches:
        p.start()
    try:
        async with factory() as holder:
            await holder.execute(
                sa_select(EnvironmentVersion).where(EnvironmentVersion.id == version.id).with_for_update()
            )
            async with factory() as poller:
                import asyncio

                changed = await asyncio.wait_for(EnvironmentBuildService.poll_in_progress_builds(poller), 5)
                await poller.rollback()
            await holder.rollback()
    finally:
        for p in reversed(patches):
            p.stop()
    assert changed == 0


def test_provider_requests_carry_explicit_timeouts():
    from unittest.mock import MagicMock as Mock

    from app.adapters.image_build import aws as build_aws
    from app.adapters.image_build import gcp as build_gcp
    from app.adapters.image_registry import aws as registry_aws

    seen = {}

    def urlopen(req, timeout=None):
        seen["timeout"] = timeout
        response = Mock()
        response.__enter__ = lambda s: s
        response.__exit__ = lambda *a: False
        response.read.return_value = b"{}"
        return response

    provider = Mock()
    provider.bearer_token.return_value = "t"
    with (
        patch("urllib.request.urlopen", urlopen),
        patch("app.adapters.credentials.get_google_credentials_provider", return_value=provider),
    ):
        build_gcp.authorized_request(None, "GET", "https://cloudbuild.googleapis.com/v1/x")
    assert seen["timeout"] and seen["timeout"] <= 60
    made = []
    with patch("boto3.client", side_effect=lambda service, **kw: made.append(kw["config"])):
        build_aws.CodeBuildImageBuildProvider()._client("us-west-1")
        registry_aws.EcrImageRegistryProvider()._client("us-west-1")
    assert len(made) == 2
    for config in made:
        assert config.connect_timeout <= 30 and config.read_timeout <= 60
        assert config.retries["total_max_attempts"] <= 5


# -- idempotent submission (step 08 review 3, P1) --------------------------------------------------------


@pytest.mark.asyncio
async def test_an_sdk_retry_after_a_lost_codebuild_reply_starts_one_build(session, admin_user, cloud):
    """CodeBuild deduplicates StartBuild calls that carry the same idempotencyToken (within 5 minutes).
    The SDK retries a call whose reply was lost; with the attempt's ID as the token, the retry returns
    the build already started instead of starting a second one that pushes the same image."""
    if cloud.name != "aws":
        pytest.skip("Cloud Build submissions are a single HTTP request with no client retry")
    from app.adapters.image_build.aws import CodeBuildImageBuildProvider

    started: dict[str, str] = {}
    calls: list[dict] = []

    def start_build(**kwargs):
        calls.append(kwargs)
        token = kwargs.get("idempotencyToken")
        if token and token in started:
            return {"build": {"id": started[token]}}
        build_id = f"bioaf-image-build:run-{len(calls)}"
        if token:
            started[token] = build_id
        return {"build": {"id": build_id}}

    codebuild = MagicMock()

    def retried_start_build(**kwargs):
        start_build(**kwargs)  # the first reply is lost
        return start_build(**kwargs)  # the SDK's automatic retry

    codebuild.start_build.side_effect = retried_start_build
    env, version = await _pipeline_env(session, admin_user.organization_id, admin_user.id, "Retry Token Env", "tok")
    patches = cloud.patches()
    for p in patches:
        p.start()
    try:
        with patch.object(CodeBuildImageBuildProvider, "_client", return_value=codebuild):
            await _build(session, admin_user.organization_id, admin_user.id, env, version)
    finally:
        for p in reversed(patches):
            p.stop()
    assert len(calls) == 2
    assert calls[0]["idempotencyToken"] == calls[1]["idempotencyToken"]
    assert len(set(started.values())) == 1
    await session.refresh(version)
    assert version.build_id == "bioaf-image-build:run-1"
    assert calls[0]["idempotencyToken"] in version.image_uri  # the token is the attempt ID
