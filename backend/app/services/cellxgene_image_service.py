"""Cellxgene image build service.

Manages the Cloud Build job for the cellxgene container image. Follows the
same pattern as notebook_image_service: embedded Dockerfile, GCS context
upload, Cloud Build submission, and polling.
"""

from __future__ import annotations

import io
import logging
import tarfile
import time
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.image_build import get_image_build_provider
from app.adapters.image_registry import get_image_registry_provider
from app.exceptions import ValidationError
from app.platform.platform_config_service import PlatformConfigService
from app.services.image_build_platform import ImagePlatform, resolve_image_credentials, resolve_image_platform
from app import runtime

logger = logging.getLogger("bioaf.cellxgene_image")

IMAGE_NAME = "bioaf-cellxgene"
IMAGE_TAG = "latest"

# The one recipe (cellxgene_recipe/README.md): the release builds the same files, so the image a customer's cloud
# builds and the released image come from one Dockerfile and one hashed lock.
RECIPE_DIR = Path(__file__).resolve().parent / "cellxgene_recipe"
RECIPE_FILES = ("Dockerfile", "requirements.lock")
DOCKERFILE_CONTENT = (RECIPE_DIR / "Dockerfile").read_text()


def get_image_uri(config: dict) -> str:
    """Construct the full image URI via the cloud-selected image registry.

    ``config`` is the cloud-resolved provider config (``ImagePlatform.config``).
    """
    return get_image_registry_provider().image_uri(config, IMAGE_NAME, IMAGE_TAG)


async def ensure_image_repository(session: AsyncSession, platform: ImagePlatform) -> str:
    """Create the cellxgene image repository if absent (idempotent).

    Uses the cellxgene ``IMAGE_NAME`` so AWS ensures the ``bioaf-cellxgene`` ECR
    repo (ECR is per-image); on GCP this is the shared Artifact Registry repo.
    """
    credentials = await resolve_image_credentials(session, platform)
    return get_image_registry_provider().ensure_repository(credentials, platform.config, IMAGE_NAME)


async def _read_config(session: AsyncSession, key: str) -> str:
    value = await PlatformConfigService.get(session, key)
    return value if value is not None else "null"


async def _set_config(session: AsyncSession, key: str, value: str) -> None:
    await PlatformConfigService.set(session, key, value)


async def _upload_build_context(session: AsyncSession, working_bucket: str) -> str:
    """Create a tar.gz with the recipe's Dockerfile and hashed lock and upload it to storage."""
    from app.adapters.registry import get_storage_adapter

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in RECIPE_FILES:
            content = (RECIPE_DIR / name).read_bytes()
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(content))

    buf.seek(0)
    object_path = "builds/bioaf-cellxgene/source.tar.gz"
    adapter = get_storage_adapter()
    await adapter.upload_file(adapter.build_uri(working_bucket, object_path), buf, content_type="application/gzip")
    logger.info("Uploaded build context to the %s bucket at %s", working_bucket, object_path)

    return object_path


async def submit_image_build(session: AsyncSession, platform: ImagePlatform, user_id: int | None = None) -> str:
    """Submit a build job for the cellxgene image. Returns the build ID."""
    runtime.require_admission("image build")
    working_bucket = await _read_config(session, "working_bucket_name")
    if not working_bucket or working_bucket == "null":
        raise ValidationError("Working bucket not configured. Deploy storage first.")

    from app.adapters.registry import get_storage_adapter

    object_path = await _upload_build_context(session, working_bucket)
    context_uri = get_storage_adapter().build_uri(working_bucket, object_path)

    image_uri = get_image_uri(platform.config)
    credentials = await resolve_image_credentials(session, platform)

    build_sa = platform.build_sa
    if platform.cloud_provider != "aws" and not build_sa:
        build_sa = getattr(credentials, "service_account_email", None)

    # The build is infrastructure work: it joins the running operation or is admitted as its own,
    # and stays active until the provider reports it settled (submission is not completion).
    from app.services import infrastructure_operations as ops

    operation_id, created = await ops.begin_image_build("cellxgene", user_id)
    try:
        build_id = get_image_build_provider().submit_build(
            credentials,
            platform.config,
            context_object_uri=context_uri,
            image_uri=image_uri,
            build_sa=build_sa,
            timeout="3600s",
        )
    except Exception:
        if created:
            await ops.finish(operation_id, ops.failed("Submitting the image build failed.", "submit_failed"))
        raise
    await ops.record_image_build(operation_id, "cellxgene", build_id)

    await _set_config(session, "cellxgene_image_build_id", build_id)
    await _set_config(session, "cellxgene_image_build_status", "WORKING")
    await _set_config(session, DIGEST_ATTEMPTS_KEY, "null")

    return build_id


async def check_build_status(session: AsyncSession, build_id: str) -> str:
    """Check the status of the image build via the image-build provider."""
    platform = await resolve_image_platform(session)
    credentials = await resolve_image_credentials(session, platform)
    return get_image_build_provider().check_build_status(credentials, platform.config, build_id)


async def request_provider_cancel(session: AsyncSession, build_id: str) -> None:
    """Ask the build provider to cancel ``build_id``; the poller records the confirmed outcome."""
    platform = await resolve_image_platform(session)
    platform.require_target()
    credentials = await resolve_image_credentials(session, platform)
    get_image_build_provider().cancel_build(credentials, platform.config, build_id)
    if await _read_config(session, "cellxgene_image_build_id") == build_id:
        await _set_config(session, "cellxgene_image_build_status", "CANCELLING")
    await session.flush()


async def build_cellxgene_image(session: AsyncSession, user_id: int | None = None) -> str:
    """Full flow: ensure the image repo exists, submit build, return build ID.

    Called when the cellxgene component is enabled. The image URI is NOT
    written until the build succeeds (via poll_image_build).
    """
    platform = await resolve_image_platform(session)
    platform.require_target()
    platform.require_build_service()

    await _set_config(session, "cellxgene_image", "null")
    await _set_config(session, "cellxgene_image_build_status", "null")
    await _set_config(session, "cellxgene_image_build_id", "null")

    # Ensure the cellxgene image repository (shared AR repo on GCP; the
    # bioaf-cellxgene ECR repo on AWS).
    await ensure_image_repository(session, platform)

    build_id = await submit_image_build(session, platform, user_id)
    return build_id


# A successful build is published only by the digest it pushed (plan 05D). While the build's result cannot be read,
# the next polls read it again; after this many attempts the build is reported failed so it can be rebuilt.
MAX_DIGEST_ATTEMPTS = 10
DIGEST_ATTEMPTS_KEY = "cellxgene_image_digest_attempts"


def _attempts(raw: str | None, build_id: str) -> int:
    """Digest reads already spent on ``build_id``. The count is stored as ``<build id>:<n>``, so a rebuild never
    inherits the previous build's count (an unscoped or other build's count is none of this build's)."""
    owner, _, count = (raw or "").rpartition(":")
    if owner != build_id:
        return 0
    try:
        return int(count)
    except ValueError:
        return 0


async def _built_digest(session: AsyncSession, platform: ImagePlatform, build_id: str) -> str | None:
    credentials = await resolve_image_credentials(session, platform)
    result = get_image_build_provider().build_result(credentials, platform.config, build_id)
    return result.image_digest if result.status == "SUCCESS" and result.image_digest else None


def _by_digest(tagged: str, digest: str) -> str:
    name = tagged.split("@", 1)[0]
    if ":" in name.rsplit("/", 1)[-1]:
        name = name.rsplit(":", 1)[0]
    return f"{name}@{digest}"


async def _publish_success(session: AsyncSession, platform: ImagePlatform, build_id: str) -> str:
    """Publish a successful build by its digest, or defer (and eventually fail) while the digest is unavailable."""
    digest = await _built_digest(session, platform, build_id)
    if not digest:
        attempts = _attempts(await _read_config(session, DIGEST_ATTEMPTS_KEY), build_id) + 1
        if attempts < MAX_DIGEST_ATTEMPTS:
            await _set_config(session, DIGEST_ATTEMPTS_KEY, f"{build_id}:{attempts}")
            logger.warning("Cellxgene build %s: image digest not readable yet (attempt %d)", build_id, attempts)
            await session.flush()
            return "SUCCESS"
        logger.error("Cellxgene build %s never reported its image digest; marking the build failed", build_id)
        await _set_config(session, DIGEST_ATTEMPTS_KEY, "null")
        await _set_config(session, "cellxgene_image_build_status", "FAILURE")
        await _set_config(session, "cellxgene_image", "null")
        await session.execute(
            text("""
            UPDATE component_states SET status = 'build_failed'
            WHERE component_key = 'cellxgene'
            AND enabled = true AND status = 'provisioning'
            """)
        )
        await session.flush()
        return "FAILURE"

    await _set_config(session, DIGEST_ATTEMPTS_KEY, "null")
    # Launches use the immutable revision this build produced, never the movable tag.
    await _set_config(session, "cellxgene_image", _by_digest(get_image_uri(platform.config), digest))
    await _set_config(session, "cellxgene_image_digest", digest)
    # Drain the wizard queue: a queued cellxgene now has its image.
    # Local import to avoid the cycle through component_queue.
    from app.services.component_queue import process_queued_components

    await process_queued_components(session)
    await session.execute(
        text("""
        UPDATE component_states SET status = 'enabled'
        WHERE component_key = 'cellxgene'
        AND enabled = true AND status = 'provisioning'
        """)
    )
    await session.flush()
    return "SUCCESS"


async def poll_image_build(session: AsyncSession) -> str | None:
    """Check if there is an active cellxgene image build and update its status.

    Called by the background task loop. Returns the current status
    or None if no active build.
    """
    build_id = await _read_config(session, "cellxgene_image_build_id")
    if not build_id or build_id == "null":
        return None

    current_status = await _read_config(session, "cellxgene_image_build_status")
    if current_status == "SUCCESS" and _attempts(await _read_config(session, DIGEST_ATTEMPTS_KEY), build_id):
        # Succeeded, but its digest could not be read yet: read it again before publishing anything.
        platform = await resolve_image_platform(session)
        if not platform.has_target:
            return None
        return await _publish_success(session, platform, build_id)
    if current_status in ("SUCCESS", "FAILURE", "CANCELLED", "TIMEOUT"):
        return current_status

    platform = await resolve_image_platform(session)
    if not platform.has_target:
        return None

    status = await check_build_status(session, build_id)
    await _set_config(session, "cellxgene_image_build_status", status)
    # The provider confirmed the outcome: settle the operation that owns this build before any
    # queued follow-on build asks for admission.
    from app.services.infrastructure_operations import settle_external_build

    await settle_external_build(build_id, status)

    if status == "SUCCESS":
        logger.info("Cellxgene image build %s completed successfully", build_id)
        return await _publish_success(session, platform, build_id)
    if status in ("FAILURE", "CANCELLED", "TIMEOUT"):
        logger.error("Cellxgene image build %s failed with status %s", build_id, status)
        await _set_config(session, "cellxgene_image", "null")
        await session.execute(
            text("""
            UPDATE component_states SET status = 'build_failed'
            WHERE component_key = 'cellxgene'
            AND enabled = true AND status = 'provisioning'
            """)
        )

    await session.flush()
    return status
