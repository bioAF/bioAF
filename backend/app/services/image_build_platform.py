"""Cloud-neutral resolution of the image build/registry context (Stage 6e).

The image services (``notebook_image_service`` / ``cellxgene_image_service``)
orchestrate the ImageRegistry + ImageBuild seams, which need a small bundle of
cloud-specific facts: the provider ``config`` dict (project/account + region,
plus the CodeBuild project on AWS), the credentials to authenticate with, and
the identity the build runs as. This module is the *single* place that resolves
that bundle (from each cloud's facts, ``_SPECS``), so the rest of both services stay
cloud-blind (they consume an ``ImagePlatform`` and never read ``gcp_*`` / ``aws_*``
keys directly).

GCP is byte-identical to the pre-Stage-6e behavior: the GCP branch reads exactly
``gcp_project_id`` / ``gcp_region`` / ``gcp_service_account_email`` and the same
``load_gcp_credentials`` path, so an existing GCP install resolves the same config
+ credentials + build SA it does today.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import ValidationError
from app.platform.cloud_provider import get_cloud_provider
from app.platform.platform_config_service import PlatformConfigService


def _clean(value: str | None) -> str:
    """Normalize a platform_config value, treating the ``"null"`` sentinel as unset."""
    if value is None or value == "null":
        return ""
    return value


@dataclass(frozen=True)
class _PlatformSpec:
    """One cloud's image-platform facts, as data (no code here asks which cloud it is)."""

    # platform_config key -> config key the providers read.
    keys: tuple[tuple[str, str], ...]
    # The registry target: (config key, the message when it is missing), in order.
    target: tuple[tuple[str, str], ...]
    # The config key a provisioned build service needs (None: serverless, nothing to provision).
    build_service_key: str | None
    # The platform_config key naming the identity a build runs as (None: the build service's own role).
    build_sa_key: str | None
    # True: the providers authenticate ambiently (no credentials object is loaded).
    ambient_credentials: bool


_SPECS: dict[str, _PlatformSpec] = {
    "aws": _PlatformSpec(
        keys=(
            ("aws_account_id", "account_id"),
            ("aws_region", "region"),
            ("aws_codebuild_project", "codebuild_project"),
        ),
        target=(("account_id", "AWS account not configured"), ("region", "AWS region not configured")),
        build_service_key="codebuild_project",
        build_sa_key=None,
        ambient_credentials=True,
    ),
    # GCP (default; byte-identical to pre-6e).
    "gcp": _PlatformSpec(
        keys=(("gcp_project_id", "project_id"), ("gcp_region", "region")),
        target=(("project_id", "GCP project not configured"), ("region", "GCP region not configured")),
        build_service_key=None,
        build_sa_key="gcp_service_account_email",
        ambient_credentials=False,
    ),
}


def _spec(cloud: str | None) -> _PlatformSpec:
    return _SPECS.get(str(cloud or ""), _SPECS["gcp"])


@dataclass
class ImagePlatform:
    """The cloud-resolved inputs the ImageRegistry/ImageBuild providers consume.

    ``config`` is the provider config dict (GCP: ``project_id`` + ``region``; AWS:
    ``account_id`` + ``region`` + ``codebuild_project``). ``build_sa`` is the
    identity the build runs as (a GCP SA email, or ``None`` to fall back to the
    credentials' own SA at submit time; always ``None`` on AWS, where the
    CodeBuild project runs as its own Terraform-provisioned role).

    Credentials are resolved lazily via :func:`resolve_image_credentials` at the
    point of each provider call (not eagerly here): AWS never needs them (boto3
    authenticates ambiently through the instance profile), and on GCP this keeps
    the credential fetch where the pre-6e code did it (so a build/poll that only
    needs the config never triggers a credential lookup).
    """

    cloud_provider: str
    config: dict
    build_sa: str | None

    def require_target(self) -> None:
        """Raise if the registry target (project/account + region) is unconfigured.

        Preserves the GCP error messages the image services raised pre-6e.
        """
        for key, message in _spec(self.cloud_provider).target:
            if not self.config.get(key):
                raise ValidationError(message)

    def require_build_service(self) -> None:
        """Raise if the build service needs provisioning that has not run.

        Cloud Build is serverless (nothing to provision); CodeBuild needs a
        project from the ``image_build`` Terraform module.
        """
        key = _spec(self.cloud_provider).build_service_key
        if key and not self.config.get(key):
            raise ValidationError("Image build is not deployed yet. Deploy the image build infrastructure first.")

    @property
    def has_target(self) -> bool:
        """True when the registry target is configured (used by pollers to no-op)."""
        return all(self.config.get(key) for key, _ in _spec(self.cloud_provider).target)


async def resolve_image_platform(session: AsyncSession) -> ImagePlatform:
    """Resolve the cloud-neutral image platform for this install, from the cloud's platform facts (``_SPECS``).
    The GCP row reproduces the pre-6e reads exactly (byte-identical on a GCP install)."""
    cloud = await get_cloud_provider(session)
    spec = _spec(cloud)
    reads = [key for key, _ in spec.keys] + ([spec.build_sa_key] if spec.build_sa_key else [])
    cfg = await PlatformConfigService.get_many(session, reads)
    config = {target: _clean(cfg.get(source)) for source, target in spec.keys}
    build_sa = (_clean(cfg.get(spec.build_sa_key)) or None) if spec.build_sa_key else None
    return ImagePlatform(cloud if cloud in _SPECS else "gcp", config, build_sa=build_sa)


async def resolve_image_credentials(session: AsyncSession, platform: ImagePlatform) -> Any:
    """Resolve the credentials object the image providers authenticate with.

    Lazy companion to :func:`resolve_image_platform`: AWS returns ``None`` (boto3
    uses the ambient instance-profile / IRSA chain); GCP loads the same
    credentials the pre-6e image services did (honoring bootstrap-SA
    impersonation via ``credential_injector.load_gcp_credentials``).
    """
    if _spec(platform.cloud_provider).ambient_credentials:
        return None
    from app.services.notebook_image_service import _get_credentials

    return await _get_credentials(session)
