"""Each Work Node image build reads its own bytes and produces its own image (step 11, stage 2).

``EnvironmentBuildService`` drives the real Cloud Build and CodeBuild providers (their calls
captured) and an in-memory object store on both clouds. Every submission must read an archive no
other submission can replace, name an image no other submission can produce, and only a verified,
owned image of the current attempt may make a version ready.
"""

from __future__ import annotations

import io
import tarfile
from collections.abc import Callable
from dataclasses import dataclass, field
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select, text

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
class VmSubmission:
    context_uri: str
    image_name: str
    idempotency: str | None = None


@dataclass
class Cloud:
    name: str
    objects: dict[str, bytes] = field(default_factory=dict)
    writes: list[tuple[str, str]] = field(default_factory=list)
    submissions: list[VmSubmission] = field(default_factory=list)
    # What the provider reports for each image name: a dict describing the image, or absent.
    images: dict[str, list[dict]] = field(default_factory=dict)
    status: dict[str, str] = field(default_factory=dict)
    # What a submission's reply does: "ok", "lost" (the build starts, the reply never arrives) or
    # "refused" (the provider answers that it started nothing). ``on_submit`` runs before it answers.
    reply: str = "ok"
    on_submit: Callable[[], object] | None = None

    def storage(self):
        from app.adapters.models import ObjectIdentity
        from app.adapters.models import DestinationExists

        storage = MagicMock()
        storage.build_uri.side_effect = lambda bucket, key: f"{SCHEME[self.name]}://{bucket}/{key.lstrip('/')}"

        async def create_only(uri, data, content_type=None, metadata=None):
            self.writes.append(("create_only", uri))
            if uri in self.objects:
                raise DestinationExists(uri)
            self.objects[uri] = bytes(data)
            return ObjectIdentity(uri=uri, size_bytes=len(data), version="v1")

        async def overwrite(uri, *args, **kwargs):
            self.writes.append(("overwrite", uri))
            body = args[0] if args else kwargs.get("body") or kwargs.get("text")
            self.objects[uri] = body.getvalue() if hasattr(body, "getvalue") else str(body).encode()

        storage.write_bytes_create_only = AsyncMock(side_effect=create_only)
        storage.upload_file = AsyncMock(side_effect=overwrite)
        storage.write_text = AsyncMock(side_effect=overwrite)
        storage.cli_copy_in.side_effect = lambda uri, dest: f"gcloud storage cp {uri} {dest}"
        return storage

    def patches(self):
        from app.adapters.image_build.aws import CodeBuildImageBuildProvider

        storage = self.storage()
        common = [patch("app.adapters.registry.get_storage_adapter", return_value=storage)]
        if self.name == "aws":
            codebuild, ec2 = MagicMock(), MagicMock()

            def start_build(**kwargs):
                from botocore.exceptions import ClientError, ReadTimeoutError

                if self.on_submit:
                    self.on_submit()
                if self.reply == "refused":
                    raise ClientError(
                        {"Error": {"Code": "InvalidInputException"}, "ResponseMetadata": {"HTTPStatusCode": 400}},
                        "StartBuild",
                    )
                env = {e["name"]: e["value"] for e in kwargs["environmentVariablesOverride"]}
                self.submissions.append(
                    VmSubmission(env["CONTEXT_URI"], env["PKR_VAR_image_name"], kwargs.get("idempotencyToken"))
                )
                if self.reply == "lost":
                    raise ReadTimeoutError(endpoint_url="https://codebuild")
                return {"build": {"id": f"bioaf-image-build:run-{len(self.submissions)}"}}

            def batch_get_builds(ids):
                return {"builds": [{"id": i, "buildStatus": self.status.get(i, "IN_PROGRESS")} for i in ids]}

            def describe_images(**kwargs):
                names = next((f["Values"] for f in kwargs.get("Filters") or [] if f["Name"] == "name"), [])
                found = [img for n in names for img in self.images.get(n, [])]
                if kwargs.get("ImageIds"):
                    found = [i for imgs in self.images.values() for i in imgs if i["ImageId"] in kwargs["ImageIds"]]
                return {"Images": found}

            codebuild.start_build.side_effect = start_build
            codebuild.batch_get_builds.side_effect = batch_get_builds
            ec2.describe_images.side_effect = describe_images
            return [
                *common,
                patch.object(CodeBuildImageBuildProvider, "_client", return_value=codebuild),
                patch.object(CodeBuildImageBuildProvider, "_ec2_client", return_value=ec2, create=True),
            ]

        def authorized_request(credentials, method, url, body=None):
            if method == "POST" and url.endswith("/builds"):
                import urllib.error

                if self.on_submit:
                    self.on_submit()
                if self.reply == "refused":
                    raise urllib.error.HTTPError(url, 400, "Bad Request", hdrs=None, fp=None)
                source = body["source"]["storageSource"]
                args = body["steps"][-1]["args"]
                name = next(a.split("=", 2)[2] for a in args if a.startswith("-var=image_name="))
                self.submissions.append(VmSubmission(f"gs://{source['bucket']}/{source['object']}", name))
                if self.reply == "lost":
                    raise TimeoutError("the reply never arrived")
                return {"metadata": {"build": {"id": f"gcp-build-{len(self.submissions)}"}}}
            if method == "GET" and "/builds/" in url:
                build_id = url.rsplit("/", 1)[-1]
                return {"status": self.status.get(build_id, "WORKING")}
            if method == "GET" and url.endswith("/getIamPolicy"):
                name = url.rsplit("/", 2)[-2]
                shared = any(i.get("_public") for i in self.images.get(name) or [])
                return {"bindings": [{"role": "roles/compute.imageUser", "members": ["allUsers"]}]} if shared else {}
            if method == "GET" and "/global/images/" in url:
                name = url.rsplit("/", 1)[-1]
                found = self.images.get(name) or []
                if not found:
                    import urllib.error

                    raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)
                return found[0]
            return {}

        return [
            *common,
            patch("app.services.notebook_image_service._get_credentials", AsyncMock(return_value=MagicMock())),
            patch("app.adapters.image_build.gcp.authorized_request", side_effect=authorized_request),
        ]

    def archive(self, uri: str) -> dict[str, bytes]:
        with tarfile.open(fileobj=io.BytesIO(self.objects[uri]), mode="r:gz") as tar:
            return {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}

    def produce(self, submission: VmSubmission, *, image_id: str, owner: str | None = None, public: bool = False):
        """The builder finished: its image exists under the submitted name."""
        if self.name == "aws":
            image = {
                "ImageId": image_id,
                "Name": submission.image_name,
                "State": "available",
                "OwnerId": owner or "043671579834",
                "Public": public,
                "CreationDate": "2026-12-21T12:00:00.000Z",
            }
        else:
            image = {
                "id": image_id,
                "name": submission.image_name,
                "status": "READY",
                "selfLink": f"https://www.googleapis.com/compute/v1/projects/{owner or 'bioaf-test'}/global/images/"
                f"{submission.image_name}",
                "labels": {"bioaf-managed": "true"},
                "_public": public,  # shared through the image's IAM policy
            }
        self.images.setdefault(submission.image_name, []).append(image)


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


async def _work_node_env(session, org_id: int, user_id: int, name: str, tag: str):
    env = Environment(
        name=name, organization_id=org_id, created_by_user_id=user_id, environment_type="work_node", visibility="team"
    )
    session.add(env)
    await session.flush()
    version = EnvironmentVersion(
        environment_id=env.id,
        version_number=1,
        build_number=1,
        status="draft",
        definition_format="conda",
        definition_content=_definition(tag),
        created_by_user_id=user_id,
    )
    session.add(version)
    await session.flush()
    return env, version


async def _second_org(session) -> int:
    org = Organization(name="Other Org", setup_complete=True)
    session.add(org)
    await session.flush()
    return org.id


async def _build(session, cloud: Cloud, org_id: int, user_id: int, env, version) -> str:
    patches = cloud.patches()
    for p in patches:
        p.start()
    try:
        return await EnvironmentBuildService.build_version(session, org_id, user_id, env.id, version.id)
    finally:
        for p in reversed(patches):
            p.stop()


async def _poll(session, cloud: Cloud) -> int:
    patches = cloud.patches()
    for p in patches:
        p.start()
    try:
        return await EnvironmentBuildService.poll_in_progress_builds(session)
    finally:
        for p in reversed(patches):
            p.stop()


@pytest.mark.asyncio
async def test_colliding_names_in_two_organizations_read_their_own_bytes_and_name_their_own_images(
    session, admin_user, cloud
):
    other_org = await _second_org(session)
    env_a, ver_a = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    env_b, ver_b = await _work_node_env(session, other_org, admin_user.id, "bench_env", "b")
    await _build(session, cloud, admin_user.organization_id, admin_user.id, env_a, ver_a)
    await _build(session, cloud, other_org, admin_user.id, env_b, ver_b)

    first, second = cloud.submissions
    assert first.context_uri != second.context_uri
    assert first.image_name != second.image_name
    assert cloud.archive(first.context_uri)["environment.yml"].decode() == _definition("a")
    assert cloud.archive(second.context_uri)["environment.yml"].decode() == _definition("b")
    # Every byte a build reads is in its own archive, published create-only; nothing is overwritten.
    assert all(kind == "create_only" for kind, _ in cloud.writes)


@pytest.mark.asyncio
async def test_a_retry_keeps_the_row_and_numbers_with_a_fresh_attempt_archive_and_image(session, admin_user, cloud):
    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    version.status = "failed"
    await session.flush()
    await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)

    first, second = cloud.submissions
    assert (version.version_number, version.build_number) == (1, 1)
    assert first.context_uri != second.context_uri
    assert first.image_name != second.image_name
    rows = (
        await session.execute(select(EnvironmentVersion).where(EnvironmentVersion.environment_id == env.id))
    ).scalars()
    assert [r.id for r in rows] == [version.id]
    if cloud.name == "aws":
        assert first.idempotency and second.idempotency and first.idempotency != second.idempotency


@pytest.mark.asyncio
async def test_only_a_verified_owned_image_of_the_current_attempt_makes_the_version_ready(session, admin_user, cloud):
    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    build_id = await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    (submission,) = cloud.submissions
    cloud.status[build_id] = "SUCCEEDED" if cloud.name == "aws" else "SUCCESS"
    cloud.produce(submission, image_id="ami-0aaa" if cloud.name == "aws" else "777")

    await _poll(session, cloud)
    await session.refresh(version)
    assert version.status == "ready"
    assert (version.vm_image or {})["image_id"] == ("ami-0aaa" if cloud.name == "aws" else "777")
    assert (version.vm_image or {})["image_name"] == submission.image_name
    assert (version.vm_image or {})["build_id"] == build_id


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "foreign_owner", "public", "two_images"])
async def test_a_successful_build_without_a_unique_owned_private_image_never_becomes_ready(
    session, admin_user, cloud, case
):
    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    build_id = await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    (submission,) = cloud.submissions
    cloud.status[build_id] = "SUCCEEDED" if cloud.name == "aws" else "SUCCESS"
    if case == "foreign_owner":
        cloud.produce(submission, image_id="ami-0bad" if cloud.name == "aws" else "1", owner="999999999999")
    elif case == "public":
        cloud.produce(submission, image_id="ami-0pub" if cloud.name == "aws" else "7", public=True)
    elif case == "two_images":
        if cloud.name == "gcp":
            pytest.skip("GCE image names are unique within a project")
        cloud.produce(submission, image_id="ami-01")
        cloud.produce(submission, image_id="ami-02")

    await _poll(session, cloud)
    await session.refresh(version)
    assert version.status == "failed"
    assert version.vm_image.get("image_id") is None


@pytest.mark.asyncio
async def test_a_rebuild_targets_a_new_image_and_the_earlier_ready_build_keeps_its_own(session, admin_user, cloud):
    from app.services.environment_service import EnvironmentService

    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    build_id = await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    cloud.status[build_id] = "SUCCEEDED" if cloud.name == "aws" else "SUCCESS"
    cloud.produce(cloud.submissions[0], image_id="ami-0aaa" if cloud.name == "aws" else "777")
    await _poll(session, cloud)
    await session.refresh(version)
    earlier = dict(version.vm_image)

    rebuilt = await EnvironmentService.rebuild_version(
        session, admin_user.organization_id, admin_user.id, env.id, version.id
    )
    await _build(session, cloud, admin_user.organization_id, admin_user.id, env, rebuilt)
    assert rebuilt.id != version.id and rebuilt.build_number == 2
    assert cloud.submissions[1].image_name != cloud.submissions[0].image_name
    await session.refresh(version)
    assert version.vm_image == earlier and version.status == "ready"


def test_the_aws_template_never_deregisters_or_deletes_an_existing_image():
    from app.services.environment_build_service import PACKER_VM_TEMPLATE_AWS

    assert "force_deregister" not in PACKER_VM_TEMPLATE_AWS
    assert "force_delete_snapshot" not in PACKER_VM_TEMPLATE_AWS


def test_image_names_are_distinct_per_attempt_and_valid_on_both_clouds():
    import re

    from app.services.environment_build_service import vm_image_name

    long_name = "A Very Long Environment Name " * 5
    a = vm_image_name(long_name, 12, 3, "0" * 32)
    b = vm_image_name(long_name, 12, 3, "f" * 32)
    assert a != b
    for name in (a, b, vm_image_name("x", 1, 1, "a" * 32)):
        assert re.fullmatch(r"[a-z]([-a-z0-9]{0,61}[a-z0-9])?", name), name


# -- The submission is recorded before it is sent, and its lost reply is reconciled -------------------


async def _version(version_id: int) -> EnvironmentVersion:
    from app.database import async_session_factory

    async with async_session_factory() as db:
        return (await db.execute(select(EnvironmentVersion).where(EnvironmentVersion.id == version_id))).scalar_one()


@pytest.mark.asyncio
async def test_a_build_submission_is_recorded_before_it_is_sent(session, admin_user, cloud):
    import asyncio

    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    await session.commit()
    seen: list = []

    def read_record():
        # The provider receives the request only after the attempt is durable (read on another connection).
        seen.append(asyncio.run_coroutine_threadsafe(_version(version.id), loop).result(10))

    loop = asyncio.get_running_loop()
    cloud.on_submit = read_record
    await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    (before,) = seen
    assert before.status == "building"
    assert before.vm_image["state"] == "submitting" and before.vm_image["image_name"]
    assert before.build_id is None


@pytest.mark.asyncio
async def test_a_lost_submission_reply_is_reconciled_from_the_image_it_produces(session, admin_user, cloud):
    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    await session.commit()
    cloud.reply = "lost"
    with pytest.raises(Exception):
        await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    row = await _version(version.id)
    assert (row.status, (row.vm_image or {})["state"]) == ("building", "submitting")

    await _poll(session, cloud)  # no image yet: still waiting, never released as unpollable
    assert (await _version(version.id)).status == "building"
    (submission,) = cloud.submissions
    cloud.produce(submission, image_id="ami-0abc" if cloud.name == "aws" else "77")
    await _poll(session, cloud)
    await session.commit()
    row = await _version(version.id)
    assert row.status == "ready"
    assert (row.vm_image or {})["state"] == "verified" and (row.vm_image or {})["image_id"] in ("ami-0abc", "77")


@pytest.mark.asyncio
async def test_a_lost_submission_with_no_image_by_its_window_fails(session, admin_user, cloud):
    from datetime import datetime, timedelta, timezone

    from app.services import work_node_images as images

    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    await session.commit()
    cloud.reply = "lost"
    with pytest.raises(Exception):
        await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    row = await _version(version.id)
    record = dict(row.vm_image)
    record["submitted_at"] = (datetime.now(timezone.utc) - images.SUBMISSION_WINDOW - timedelta(minutes=1)).isoformat()
    await session.execute(
        text("UPDATE environment_versions SET vm_image = CAST(:v AS jsonb) WHERE id = :id"),
        {"v": __import__("json").dumps(record), "id": version.id},
    )
    await session.commit()
    session.expire_all()
    await _poll(session, cloud)
    await session.commit()
    row = await _version(version.id)
    assert row.status == "failed" and (row.vm_image or {})["reason"] == "submission_unconfirmed"


@pytest.mark.asyncio
async def test_a_refused_submission_fails_the_version_at_once(session, admin_user, cloud):
    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    await session.commit()
    cloud.reply = "refused"
    with pytest.raises(Exception):
        await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    row = await _version(version.id)
    assert row.status == "failed" and (row.vm_image or {})["reason"] == "submission_refused"


# -- Review round 2: a result is applied only to the attempt the database still records --------------


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["ok", "lost"])
async def test_an_attempt_replaced_during_image_inspection_never_becomes_ready(session, admin_user, cloud, reply):
    import asyncio

    from sqlalchemy import text

    from app.services import environment_build_service as esb

    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    await session.commit()
    cloud.reply = reply
    try:
        build_id = await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    except Exception:
        build_id = None
    await session.commit()
    (submission,) = cloud.submissions
    if build_id:
        cloud.status[build_id] = "SUCCEEDED" if cloud.name == "aws" else "SUCCESS"
    cloud.produce(submission, image_id="ami-0aaa" if cloud.name == "aws" else "777")

    async def replace_attempt():
        from app.database import async_session_factory

        async with async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE environment_versions SET build_id = NULL, vm_image = jsonb_set(vm_image, "
                    "'{attempt_id}', '\"newer\"') || '{\"state\": \"submitting\"}'::jsonb WHERE id = :id"
                ),
                {"id": version.id},
            )
            await db.commit()

    loop = asyncio.get_running_loop()
    patches = cloud.patches()
    for p in patches:
        p.start()
    try:
        real = esb.get_image_build_provider()

        class Replacing:
            def __getattr__(self, name):
                return getattr(real, name)

            def inspect_vm_image(self, *a, **kw):
                asyncio.run_coroutine_threadsafe(replace_attempt(), loop).result(10)
                return real.inspect_vm_image(*a, **kw)

        with patch.object(esb, "get_image_build_provider", return_value=Replacing()):
            await EnvironmentBuildService.poll_in_progress_builds(session)
        await session.commit()
    finally:
        for p in reversed(patches):
            p.stop()
    row = await _version(version.id)
    assert row.status == "building"
    assert (row.vm_image or {})["attempt_id"] == "newer"


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["ok", "lost"])
async def test_a_submission_reserved_in_another_deployment_never_becomes_ready(session, admin_user, cloud, reply):
    """Review round 3: an image under the attempt's name in this deployment is not another deployment's build."""
    from sqlalchemy import text

    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    await session.commit()
    cloud.reply = reply
    try:
        build_id = await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    except Exception:
        build_id = None
    await session.commit()
    (submission,) = cloud.submissions
    if build_id:
        cloud.status[build_id] = "SUCCEEDED" if cloud.name == "aws" else "SUCCESS"
    cloud.produce(submission, image_id="ami-0aaa" if cloud.name == "aws" else "777")
    await session.execute(
        text(
            'UPDATE environment_versions SET vm_image = vm_image || \'{"region": "elsewhere-1"}\'::jsonb WHERE id = :id'
        ),
        {"id": version.id},
    )
    await session.commit()
    session.expire_all()  # the poller reads the row as stored
    await _poll(session, cloud)
    await session.commit()
    row = await _version(version.id)
    assert row.status == "failed"
    assert "deployment_changed" in str(row.vm_image)


def test_a_launch_refuses_an_image_recorded_for_another_deployment():
    from app.services.work_node_images import scope_mismatch

    record = {"provider": "ec2", "location": "111122223333", "region": "us-west-1"}
    assert scope_mismatch(record, {"provider": "ec2", "location": "111122223333", "region": "us-east-1"})
    assert not scope_mismatch(record, {"provider": "ec2", "location": "111122223333", "region": "us-west-1"})
    assert not scope_mismatch({"image_id": "legacy"}, {"provider": "ec2", "location": "1", "region": "r"})


@pytest.mark.asyncio
@pytest.mark.parametrize("produced", [False, True])
async def test_an_in_flight_build_from_before_the_upgrade_is_ready_only_with_its_verified_image(
    session, admin_user, cloud, produced
):
    """Review round 4: a pre-upgrade build (no vm_image record) passes the same artifact decision."""
    from app.services import work_node_images as images

    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    build_id = await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    (submission,) = cloud.submissions
    version.vm_image = None  # what a build recorded before this release looks like
    await session.commit()
    cloud.status[build_id] = "SUCCEEDED" if cloud.name == "aws" else "SUCCESS"
    if produced:
        cloud.produce(submission, image_id="ami-0aaa" if cloud.name == "aws" else "777")
    for _ in range(images.MAX_INSPECTIONS + 1):
        await _poll(session, cloud)
        await session.commit()
    row = await _version(version.id)
    assert row.status == ("ready" if produced else "failed")


@pytest.mark.asyncio
async def test_legacy_evidence_is_never_written_over_a_newer_attempt(session, admin_user, cloud):
    """Review round 5: the synthesized record lands only on the exact build that still has none."""
    from sqlalchemy import text

    from app.services import environment_build_service as esb

    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    build_id = await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    version.vm_image = None
    await session.commit()
    cloud.status[build_id] = "SUCCEEDED" if cloud.name == "aws" else "SUCCESS"
    real = esb._legacy_vm_image_record

    async def newer_attempt_first(db, v, b):
        from app.database import async_session_factory

        async with async_session_factory() as other:
            await other.execute(
                text(
                    "UPDATE environment_versions SET build_id = 'newer-build', "
                    'vm_image = \'{"attempt_id": "newer", "state": "submitted"}\'::jsonb WHERE id = :id'
                ),
                {"id": v.id},
            )
            await other.commit()
        return await real(db, v, b)

    with patch.object(esb, "_legacy_vm_image_record", side_effect=newer_attempt_first):
        await _poll(session, cloud)
    await session.commit()
    row = await _version(version.id)
    assert (row.build_id, (row.vm_image or {}).get("attempt_id")) == ("newer-build", "newer")


@pytest.mark.asyncio
async def test_the_build_archive_is_uploaded_with_no_row_lock_held(session, admin_user, cloud):
    from sqlalchemy import text

    from app.services import environment_build_service as esb

    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    await session.commit()
    real = esb._upload_vm_build_context
    seen = {}

    async def check_lock(*a, **kw):
        from app.database import async_session_factory

        async with async_session_factory() as other:
            await other.execute(
                text("SELECT id FROM environment_versions WHERE id = :id FOR UPDATE NOWAIT"), {"id": version.id}
            )
            seen["unlocked"] = True
            await other.rollback()
        return await real(*a, **kw)

    with patch.object(esb, "_upload_vm_build_context", side_effect=check_lock):
        await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    assert seen.get("unlocked")


@pytest.mark.asyncio
async def test_a_build_superseded_during_its_upload_is_never_submitted(session, admin_user, cloud):
    """Review round 6: the attempt is re-proved immediately before dispatch."""
    from sqlalchemy import text

    from app.exceptions import ConflictError
    from app.services import environment_build_service as esb

    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    await session.commit()
    real = esb._upload_vm_build_context

    async def replaced_while_uploading(*a, **kw):
        from app.database import async_session_factory

        result = await real(*a, **kw)
        async with async_session_factory() as other:
            await other.execute(
                text(
                    "UPDATE environment_versions SET vm_image = jsonb_set(vm_image, '{attempt_id}', "
                    "to_jsonb(CAST('newer' AS text))) WHERE id = :id"
                ),
                {"id": version.id},
            )
            await other.commit()
        return result

    with patch.object(esb, "_upload_vm_build_context", side_effect=replaced_while_uploading):
        with pytest.raises(ConflictError):
            await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    assert cloud.submissions == []


@pytest.mark.asyncio
async def test_unresolvable_build_credentials_fail_the_attempt_at_once(session, admin_user, cloud):
    from app.services import environment_build_service as esb

    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    await session.commit()
    with patch.object(esb, "resolve_image_credentials", AsyncMock(side_effect=RuntimeError("no credentials"))):
        with pytest.raises(RuntimeError):
            await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    row = await _version(version.id)
    assert row.status == "failed" and "credentials_unavailable" in str(row.vm_image)
    assert cloud.submissions == []


@pytest.mark.asyncio
async def test_a_legacy_builds_image_is_inspected_with_no_row_lock_held(session, admin_user, cloud):
    """Review round 7: the guarded legacy record is committed before the provider is inspected, so no
    environment version stays locked across that wait."""
    from sqlalchemy import text

    from app.services import environment_build_service as esb

    env, version = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Bench Env", "a")
    build_id = await _build(session, cloud, admin_user.organization_id, admin_user.id, env, version)
    version.vm_image = None
    await session.commit()
    cloud.status[build_id] = "SUCCEEDED" if cloud.name == "aws" else "SUCCESS"
    provider = esb.get_image_build_provider()
    real = provider.inspect_vm_image
    seen = {}

    def check_lock(*a, **kw):
        import asyncio as aio

        from app.database import async_session_factory

        async def probe():
            async with async_session_factory() as other:
                await other.execute(
                    text("SELECT id FROM environment_versions WHERE id = :id FOR UPDATE NOWAIT"), {"id": version.id}
                )
                seen["unlocked"] = True
                await other.rollback()

        aio.run(probe())
        return real(*a, **kw)

    with (
        patch.object(esb, "get_image_build_provider", return_value=provider),
        patch.object(provider, "inspect_vm_image", side_effect=check_lock),
    ):
        await _poll(session, cloud)
    assert seen.get("unlocked")


@pytest.mark.asyncio
async def test_polling_releases_each_builds_row_before_the_next_builds_provider_read(session, admin_user, cloud):
    """Round 8 item 14: with two builds in progress, the first build's recorded change is committed before
    the second build's status is read from the provider: no version stays locked across that wait."""
    from sqlalchemy import text


    env_a, a = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Env A", "a")
    build_a = await _build(session, cloud, admin_user.organization_id, admin_user.id, env_a, a)
    env_b, b = await _work_node_env(session, admin_user.organization_id, admin_user.id, "Env B", "b")
    build_b = await _build(session, cloud, admin_user.organization_id, admin_user.id, env_b, b)
    await session.commit()
    cloud.status[build_a] = "FAILED" if cloud.name == "aws" else "FAILURE"  # A changes (failed)
    cloud.status[build_b] = "IN_PROGRESS" if cloud.name == "aws" else "WORKING"
    from app.services import notebook_image_service

    real = notebook_image_service.check_build_status
    seen = {}

    async def probe(db, build_id):
        if build_id == build_b:
            from app.database import async_session_factory

            async with async_session_factory() as other:
                await other.execute(
                    text("SELECT id FROM environment_versions WHERE id = :id FOR UPDATE NOWAIT"), {"id": a.id}
                )
                seen["unlocked"] = True
                await other.rollback()
        return await real(db, build_id)

    with patch.object(notebook_image_service, "check_build_status", side_effect=probe):
        await _poll(session, cloud)
    await session.commit()
    assert seen.get("unlocked")
