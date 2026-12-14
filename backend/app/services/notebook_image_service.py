"""Notebook image build service.

Manages the Artifact Registry repository and Cloud Build jobs for the
bioaf-scrna notebook environment image. Uses REST APIs with google-auth
credentials to avoid additional package dependencies.
"""

from __future__ import annotations

import asyncio

import io
import logging
import tarfile
import time

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.credentials.credential_injector import load_gcp_credentials
from app.services import notebook_runtime
from app.services.notebook_runtime import add_check_script
from app.adapters.image_build import get_image_build_provider
from app.adapters.image_build.base import BuildResult
from app.adapters.image_registry import get_image_registry_provider
from app.adapters.image_registry.gcp import AR_REPO_ID
from app.exceptions import StateError, ValidationError
from app.services.image_build_platform import ImagePlatform, resolve_image_credentials, resolve_image_platform
from app import runtime

logger = logging.getLogger("bioaf.notebook_image")

IMAGE_NAME = "bioaf-scrna"
IMAGE_TAG = "latest"
# The default scientific environment the first successful build creates (and later builds version).
DEFAULT_ENVIRONMENT_NAME = "bioAF scRNA-seq"

# The recipe lives in app/services/scrna_recipe.py, importable without settings or secrets, so the standalone
# script (app/cli/render_scrna_image.py) renders exactly what this service uploads.
from app.services.scrna_recipe import DOCKERFILE_CONTENT  # noqa: E402


def _render_dockerfile() -> str:
    """Fill the storage-client pip packages from the cloud-selected adapter.

    Keeps the cloud-specific storage dependency out of the service-layer template;
    the storage backend owns which client libraries a built image needs.
    """
    from app.adapters.registry import get_storage_adapter

    return DOCKERFILE_CONTENT.replace("__STORAGE_PIP_PACKAGES__", get_storage_adapter().image_storage_pip_packages())


def get_image_uri(config: dict) -> str:
    """Construct the full image URI via the cloud-selected image registry.

    ``config`` is the cloud-resolved provider config (``ImagePlatform.config``):
    project_id+region on GCP, account_id+region on AWS.
    """
    return get_image_registry_provider().image_uri(config, IMAGE_NAME, IMAGE_TAG)


async def _get_credentials(session: AsyncSession):
    """Load GCP credentials via the central credential_injector.

    Routes through `credential_injector.load_gcp_credentials` so that
    `gcp_bootstrap_sa_email` impersonation is honored (bioaf-bootstrap holds
    `roles/cloudbuild.builds.editor` and `roles/artifactregistry.admin`,
    which bioaf-app does not).
    """
    from app.platform.platform_config_service import PlatformConfigService

    config = await PlatformConfigService.get_many(
        session,
        [
            "gcp_credential_source",
            "gcp_service_account_key",
            "gcp_service_account_email",
            "gcp_bootstrap_sa_email",
        ],
    )

    # An explicit "null" string sentinel from earlier code paths means
    # "no key set"; let the injector see it as absent.
    if config.get("gcp_service_account_key") in ("null", None, ""):
        config.pop("gcp_service_account_key", None)
        # Without a key, fall back to ADC even if the source claims keys.
        if config.get("gcp_credential_source") == "service_account_key":
            config["gcp_credential_source"] = "vm_default"

    return load_gcp_credentials(config)


async def _read_config(session: AsyncSession, key: str) -> str:
    """Read a single platform_config value."""
    from app.platform.platform_config_service import PlatformConfigService

    val = await PlatformConfigService.get(session, key)
    return val if val is not None else "null"


async def _set_config(session: AsyncSession, key: str, value: str) -> None:
    """Upsert a platform_config key."""
    from app.platform.platform_config_service import PlatformConfigService

    await PlatformConfigService.set(session, key, value)


async def ensure_image_repository(session: AsyncSession, platform: ImagePlatform) -> str:
    """Create the image repository if it does not exist (idempotent).

    Returns the repository resource name. Delegates the cloud-specific repo-ensure
    to the image-registry provider (GCP: a shared Artifact Registry repo; AWS: a
    per-image ECR repository named ``bioaf-scrna``).
    """
    credentials = await resolve_image_credentials(session, platform)
    return get_image_registry_provider().ensure_repository(credentials, platform.config, IMAGE_NAME)


async def ensure_artifact_registry(session: AsyncSession, project_id: str, region: str) -> str:
    """Ensure the shared Artifact Registry repo (GCP-only; environment builds).

    Retained for ``environment_build_service`` (the work-node / conda Packer image
    build, a GCP-only residual island whose AWS analog is an AMI). The cloud-neutral
    notebook/cellxgene path uses :func:`ensure_image_repository` instead.
    """
    credentials = await _get_credentials(session)
    return get_image_registry_provider().ensure_repository(
        credentials, {"project_id": project_id, "region": region}, IMAGE_NAME
    )


async def _upload_build_context(session: AsyncSession, working_bucket: str) -> str:
    """Create a tar.gz with the Dockerfile and upload to the working bucket.

    Returns the storage object path (bucket-relative).
    """
    from app.adapters.registry import get_storage_adapter

    # Create tar.gz in memory with the Dockerfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        dockerfile_bytes = _render_dockerfile().encode()
        info = tarfile.TarInfo(name="Dockerfile")
        info.size = len(dockerfile_bytes)
        info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(dockerfile_bytes))
        add_check_script(tar)

    buf.seek(0)
    object_path = "builds/bioaf-scrna/source.tar.gz"
    adapter = get_storage_adapter()
    await adapter.upload_file(adapter.build_uri(working_bucket, object_path), buf, content_type="application/gzip")
    logger.info("Uploaded build context to the %s bucket at %s", working_bucket, object_path)

    return object_path


async def submit_image_build(session: AsyncSession, platform: ImagePlatform, user_id: int | None = None) -> str:
    """Submit a build job to build and push the bioaf-scrna image.

    Returns the backend build ID (Cloud Build id on GCP, CodeBuild id on AWS).
    """
    runtime.require_admission("image build")
    working_bucket = await _read_config(session, "working_bucket_name")
    if not working_bucket or working_bucket == "null":
        raise ValidationError("Working bucket not configured. Deploy storage first.")

    # Upload Dockerfile as build context
    from app.adapters.registry import get_storage_adapter

    object_path = await _upload_build_context(session, working_bucket)
    context_uri = get_storage_adapter().build_uri(working_bucket, object_path)

    image_uri = get_image_uri(platform.config)
    credentials = await resolve_image_credentials(session, platform)

    # On GCP, fall back to the credentials' own SA when no explicit build SA is
    # configured (matches the pre-6e behavior). AWS has no build SA.
    build_sa = platform.build_sa
    if platform.cloud_provider != "aws" and not build_sa:
        build_sa = getattr(credentials, "service_account_email", None)

    # Submit the build via the cloud-selected image-build provider.
    # The build is infrastructure work: it joins the running operation or is admitted as its own,
    # and stays active until the provider reports it settled (submission is not completion).
    from app.services import infrastructure_operations as ops

    operation_id, created = await ops.begin_image_build("notebook", user_id)
    try:
        build_id = get_image_build_provider().submit_build(
            credentials,
            platform.config,
            context_object_uri=context_uri,
            image_uri=image_uri,
            build_sa=build_sa,
            # ~100 minutes on E2_HIGHCPU_8; one build passed 2h (Cloud Build 17da2361). Headroom on both clouds.
            timeout="14400s",
        )
    except Exception:
        if created:
            await ops.finish(operation_id, ops.failed("Submitting the image build failed.", "submit_failed"))
        raise
    await ops.record_image_build(operation_id, "notebook", build_id)

    # Store build ID for monitoring
    await _set_config(session, "notebook_image_build_id", build_id)
    await _set_config(session, "notebook_image_build_status", "WORKING")

    return build_id


async def check_build_status(session: AsyncSession, build_id: str) -> str:
    """Check the status of an image build.

    Returns one of: QUEUED, WORKING, SUCCESS, FAILURE, CANCELLED, TIMEOUT (or
    UNKNOWN). Delegates the cloud-specific status read to the image-build provider.
    """
    platform = await resolve_image_platform(session)
    credentials = await resolve_image_credentials(session, platform)
    # A blocking SDK read (boto3 / google-auth requests): off the event loop.
    return await asyncio.to_thread(
        get_image_build_provider().check_build_status, credentials, platform.config, build_id
    )


SCIENTIFIC_IMAGE_DIGEST_KEY = "bioaf_scrna_image_digest"
# How many times a successful build's unreadable result has been read; publishing waits meanwhile.
SCIENTIFIC_IMAGE_EVIDENCE_ATTEMPTS_KEY = "notebook_image_evidence_attempts"
MAX_EVIDENCE_ATTEMPTS = 10


def _attempts(value: str | None) -> int:
    try:
        return max(int(value or 0), 0)
    except ValueError:
        return 0


async def _reset_scientific_image(session: AsyncSession) -> None:
    """Before a new build: no image, digest or pending evidence read from an earlier one."""
    for key in ("bioaf_scrna_image", SCIENTIFIC_IMAGE_DIGEST_KEY, SCIENTIFIC_IMAGE_EVIDENCE_ATTEMPTS_KEY):
        await _set_config(session, key, "null")


async def scientific_image(session: AsyncSession) -> str | None:
    """The built-in scientific image a session without an EnvironmentVersion runs, or None.

    Pinned to the digest its build pushed when one was recorded; an administrator's own image (which
    clears the digest) is used as given.
    """
    image = (await _read_config(session, "bioaf_scrna_image") or "").strip()
    if not image or image == "null":
        return None
    digest = (await _read_config(session, SCIENTIFIC_IMAGE_DIGEST_KEY) or "").strip()
    return notebook_runtime.launch_image(image, {"image_digest": digest} if digest != "null" else None)


async def check_build_result(session: AsyncSession, build_id: str) -> BuildResult:
    """The build's status with its pushed image digest and the runtime check's evidence (plan 03.5B).

    Unreadable evidence is no evidence: the version is recorded unverified and launched by its tag,
    and the build poll that asked carries on.
    """
    try:
        platform = await resolve_image_platform(session)
        credentials = await resolve_image_credentials(session, platform)
        return await asyncio.to_thread(get_image_build_provider().build_result, credentials, platform.config, build_id)
    except Exception as exc:
        logger.warning("Could not read the result of build %s: %s", build_id, type(exc).__name__)
        return BuildResult("UNKNOWN", None, None)


async def request_provider_cancel(session: AsyncSession, build_id: str) -> None:
    """Ask the build provider to cancel ``build_id``. A request is not settlement: the build poller
    records CANCELLED (and the component state) only once the provider reports it."""
    platform = await resolve_image_platform(session)
    platform.require_target()
    credentials = await resolve_image_credentials(session, platform)
    get_image_build_provider().cancel_build(credentials, platform.config, build_id)
    if await _read_config(session, "notebook_image_build_id") == build_id:
        await _set_config(session, "notebook_image_build_status", "CANCELLING")
    await session.flush()


async def cancel_build(session: AsyncSession, user_id: int | None = None) -> str:
    """Cancel the active notebook image build.

    The cancellation goes through the infrastructure operation that owns the build, so every admin
    sees it stopping and exclusion holds until the provider confirms it. Returns the build ID.
    Raises a DomainError if there is no active build to cancel.
    """
    build_id = await _read_config(session, "notebook_image_build_id")
    if not build_id or build_id == "null":
        raise ValidationError("No active build to cancel.")

    current_status = await _read_config(session, "notebook_image_build_status")
    if current_status in ("SUCCESS", "FAILURE", "CANCELLED", "TIMEOUT"):
        raise StateError(f"Build already finished with status {current_status}.")

    from app.services import infrastructure_operations as ops

    owner = await ops.operation_for_build(session, build_id)
    if owner is not None and user_id is not None:
        await ops.request_cancel(session, owner, user_id)
    else:
        await request_provider_cancel(session, build_id)
    return build_id


async def build_notebook_image(session: AsyncSession, user_id: int | None = None) -> str:
    """Full flow: ensure the image repo, submit build, store image URI on success.

    Called when a notebook component (rstudio/jupyterhub) is enabled.
    The image URI is NOT written until the build succeeds (via poll_image_build).
    Returns the build ID.
    """
    platform = await resolve_image_platform(session)
    platform.require_target()
    platform.require_build_service()

    # Clear any stale image URI (and its digest) from a previous failed build attempt
    await _reset_scientific_image(session)
    # Reset build tracking so poll_image_build picks up the new build
    await _set_config(session, "notebook_image_build_status", "null")
    await _set_config(session, "notebook_image_build_id", "null")
    # Store the AR repo path (GCP-only; the ECR URI is derived per-image). Nothing
    # in the backend reads this key, but it is kept for GCP byte-identity.
    if platform.cloud_provider != "aws":
        await _set_config(
            session,
            "artifact_registry_repo",
            f"{platform.config['region']}-docker.pkg.dev/{platform.config['project_id']}/{AR_REPO_ID}",
        )

    # Create the image repository (idempotent)
    await ensure_image_repository(session, platform)

    # Submit build
    build_id = await submit_image_build(session, platform, user_id)

    return build_id


async def _ensure_default_environment(
    session: AsyncSession, image_uri: str, result: BuildResult | None = None, build_id: str = ""
) -> None:
    """Create the default scRNA-seq environment if none exists yet.

    Called after a successful notebook image build so users have an
    environment to select immediately.
    """
    from app.models.environment import Environment
    from app.models.environment_version import EnvironmentVersion

    # Get the org -- single-tenant, so take the first one
    row = (await session.execute(text("SELECT id FROM organizations LIMIT 1"))).fetchone()
    if not row:
        logger.warning("No organization found; skipping default environment creation")
        return
    org_id = row[0]

    # Get the first admin user to attribute creation to
    admin_row = (
        await session.execute(
            text(
                "SELECT u.id FROM users u "
                "JOIN roles r ON u.role_id = r.id "
                "WHERE u.organization_id = :org_id AND r.name = 'admin' "
                "ORDER BY u.id LIMIT 1"
            ).bindparams(org_id=org_id)
        )
    ).fetchone()
    if not admin_row:
        logger.warning("No admin user found; skipping default environment creation")
        return
    user_id = admin_row[0]

    definition = _render_dockerfile()

    def _version(env_id: int, number: int) -> EnvironmentVersion:
        return EnvironmentVersion(
            environment_id=env_id,
            version_number=number,
            status="ready",
            definition_format="dockerfile",
            definition_content=definition,
            image_uri=image_uri,
            created_by_user_id=user_id,
            # What the build's own evidence proved (plan 03.5B); unverified without it.
            notebook_capability=notebook_runtime.capability_from_build(
                "dockerfile",
                definition,
                result or BuildResult("SUCCESS", None, None),
                image_uri=image_uri,
                build_id=build_id,
            ),
        )

    # The default environment already exists: a changed definition or a new pushed digest is a new version
    # (plan 05E). Earlier versions keep their own definition, digest and runs; a rebuild that changes nothing
    # adds nothing.
    default = (
        await session.execute(
            select(Environment)
            .where(Environment.organization_id == org_id, Environment.name == DEFAULT_ENVIRONMENT_NAME)
            .where(Environment.environment_type == "notebook", Environment.template_key.is_(None))
            .order_by(Environment.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if default is not None:
        latest = (
            await session.execute(
                select(EnvironmentVersion)
                .where(EnvironmentVersion.environment_id == default.id)
                .order_by(EnvironmentVersion.version_number.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        candidate = _version(default.id, (latest.version_number + 1) if latest else 1)
        new_digest = (candidate.notebook_capability or {}).get("image_digest")
        if (
            latest is not None
            and latest.definition_content == definition
            and (latest.notebook_capability or {}).get("image_digest") == new_digest
        ):
            logger.info("Default environment %d already has this image; no new version", default.id)
            return
        session.add(candidate)
        await session.flush()
        logger.info("Added version %d to default environment %d", candidate.version_number, default.id)
        return

    # Otherwise create it only for an organization with no environment yet: an administrator's own
    # environments are never replaced or versioned by this build.
    existing = (
        await session.execute(
            text("SELECT id FROM environments WHERE organization_id = :org_id LIMIT 1").bindparams(org_id=org_id)
        )
    ).fetchone()
    if existing:
        logger.info("Environment already exists for org %d; skipping default creation", org_id)
        return

    env = Environment(
        name=DEFAULT_ENVIRONMENT_NAME,
        description="Default single-cell RNA-seq environment with scanpy, Seurat, and RStudio",
        organization_id=org_id,
        created_by_user_id=user_id,
        visibility="team",
    )
    session.add(env)
    await session.flush()

    version = _version(env.id, 1)
    session.add(version)
    await session.flush()

    logger.info("Created default environment '%s' (id=%d) with image %s", env.name, env.id, image_uri)


async def _publish_scientific_image(session: AsyncSession, build_id: str, platform) -> None:
    """Publish a successful build: its image, the digest it pushed, and the default environment.

    Deferred while the build's result cannot be read (see ``MAX_EVIDENCE_ATTEMPTS``).
    """
    # Now that the build succeeded, write the image URI and the digest it pushed; launches pin to
    # the digest (scientific_image), so a moved tag never changes what runs.
    image_uri = get_image_uri(platform.config)
    result = await check_build_result(session, build_id)
    if result.status == "UNKNOWN":
        # The result could not be read (a transient failure), which is not "no evidence": read it
        # again on the next poll, and publish by tag, unverified, only after the last attempt.
        attempts = _attempts(await _read_config(session, SCIENTIFIC_IMAGE_EVIDENCE_ATTEMPTS_KEY)) + 1
        if attempts < MAX_EVIDENCE_ATTEMPTS:
            await _set_config(session, SCIENTIFIC_IMAGE_EVIDENCE_ATTEMPTS_KEY, str(attempts))
            logger.warning("Build %s result unreadable (attempt %d); retrying", build_id, attempts)
            return
    await _set_config(session, SCIENTIFIC_IMAGE_EVIDENCE_ATTEMPTS_KEY, "null")
    await _set_config(session, "bioaf_scrna_image", image_uri)
    await _set_config(session, SCIENTIFIC_IMAGE_DIGEST_KEY, result.image_digest or "null")
    # Drain the wizard's queue: any rstudio/jupyterhub queued before the
    # image existed can now flip to enabled (or stay provisioning if
    # compute is not up yet). Local import to avoid a cycle through
    # component_queue -> notebook_image_service.build_notebook_image.
    from app.services.component_queue import process_queued_components

    await process_queued_components(session)
    # Update component states for notebook components
    await session.execute(
        text("""
        UPDATE component_states SET status = 'enabled'
        WHERE component_key IN ('rstudio', 'jupyterhub')
        AND enabled = true AND status = 'provisioning'
        """)
    )
    # Create default environment if none exists yet, with what this build proved.
    await _ensure_default_environment(session, image_uri, result, build_id)


async def poll_image_build(session: AsyncSession) -> str | None:
    """Check if there is an active image build and update its status.

    Called by the background task loop. Returns the current status
    or None if no active build.
    """
    build_id = await _read_config(session, "notebook_image_build_id")
    if not build_id or build_id == "null":
        return None

    current_status = await _read_config(session, "notebook_image_build_status")
    if current_status == "SUCCESS" and _attempts(await _read_config(session, SCIENTIFIC_IMAGE_EVIDENCE_ATTEMPTS_KEY)):
        # Succeeded, but its result could not be read yet: try again before publishing.
        platform = await resolve_image_platform(session)
        if platform.has_target:
            await _publish_scientific_image(session, build_id, platform)
            await session.flush()
        return current_status
    if current_status in ("SUCCESS", "FAILURE", "CANCELLED", "TIMEOUT"):
        return current_status

    platform = await resolve_image_platform(session)
    if not platform.has_target:
        return None

    status = await check_build_status(session, build_id)
    await _set_config(session, "notebook_image_build_status", status)
    # The provider confirmed the outcome: settle the operation that owns this build before any
    # queued follow-on build asks for admission.
    from app.services.infrastructure_operations import settle_external_build

    await settle_external_build(build_id, status)

    if status == "SUCCESS":
        logger.info("Notebook image build %s completed successfully", build_id)
        await _publish_scientific_image(session, build_id, platform)
    elif status in ("FAILURE", "CANCELLED", "TIMEOUT"):
        logger.error("Notebook image build %s failed with status %s", build_id, status)
        # Clear the image URI since the build failed
        await _set_config(session, "bioaf_scrna_image", "null")
        await _set_config(session, SCIENTIFIC_IMAGE_DIGEST_KEY, "null")
        # Mark notebook components as build_failed so the UI shows retry
        await session.execute(
            text("""
            UPDATE component_states SET status = 'build_failed'
            WHERE component_key IN ('rstudio', 'jupyterhub')
            AND enabled = true AND status = 'provisioning'
            """)
        )

    await session.flush()
    return status
