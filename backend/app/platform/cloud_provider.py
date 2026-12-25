"""Cloud provider identity and backend-resolution policy (the keystone).

bioAF runs on exactly one cloud per install. ``cloud_provider`` is a single
``platform_config`` key (``gcp`` | ``aws``), set once at install and immutable
thereafter, that is the sole answer to "which cloud is this?". Every BAL seam
resolves its backend from it, so the rest of the multi-platform design hangs on
this module.

Resolution rule for a seam:

    resolve_backend(seam) = per_seam_override ?? POLICY[cloud_provider][seam]

A per-seam override (``platform_config.<seam>_backend``) wins for testing / mixed
setups, BUT resolution FAILS CLOSED: an override naming a backend that is invalid
for ``(cloud_provider, seam)`` (e.g. ``storage_backend=s3`` on a ``gcp`` install)
raises rather than being honored. The backend, not just the frontend, is the
source of truth for valid combos, so a bad prefill/API config cannot half-break a
running install. The stage-8 ``/stack-options`` endpoint reads this same policy.

Backward compatibility: existing GCP installs have no ``cloud_provider`` row, so
the unset default is ``gcp`` and the ``gcp`` policy row equals each seam's current
hard-default backend. Resolving from the policy therefore changes no behavior on a
GCP install (it returns exactly what the factories pick today).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.platform_config_service import PlatformConfigService

logger = logging.getLogger("bioaf.cloud_provider")

# The single authoritative platform_config key for cloud identity.
CLOUD_PROVIDER_KEY = "cloud_provider"

# Default when the key is unset: existing GCP installs and local dev have no
# cloud_provider row and must keep behaving as GCP.
DEFAULT_CLOUD_PROVIDER = "gcp"

# cloud_provider -> {seam: default backend}. These are the substrate seams whose
# backend is determined purely by the cloud, plus storage (which stage 2 decouples
# from compute_stack so it too resolves from the cloud). The compute backend
# (kubernetes) is a workload choice, not cloud-derived, so it is intentionally
# absent here. The gcp row must mirror each seam's current
# hard-default (see the module docstring's backward-compatibility note).
POLICY: dict[str, dict[str, str]] = {
    "gcp": {
        "storage": "gcs",
        "work_node": "gce",
        "iam": "gcp",
        "billing": "gcp",
        "messaging": "gcp",
        "secrets": "gcp",
        "log_sink": "gcp",
        "credentials": "gcp",
        "cluster_auth": "gke",
        "pod_identity": "gke",
        "image_registry": "artifact_registry",
        "image_build": "cloud_build",
    },
    "aws": {
        "storage": "s3",
        "work_node": "ec2",
        "iam": "aws",
        "billing": "aws",
        "messaging": "aws",
        "secrets": "aws",
        "log_sink": "aws",
        "credentials": "aws",
        "cluster_auth": "eks",
        "pod_identity": "eks",
        "image_registry": "ecr",
        "image_build": "codebuild",
    },
}

# The seams the policy governs. Both cloud rows define the same set.
SEAMS: frozenset[str] = frozenset(POLICY[DEFAULT_CLOUD_PROVIDER])

# The clouds the policy supports today. on_prem is likely-future, out of scope.
SUPPORTED_CLOUD_PROVIDERS: tuple[str, ...] = tuple(POLICY)


class InvalidBackendError(ValueError):
    """A ``(cloud_provider, seam, backend)`` combination the policy disallows.

    Raised on an unknown cloud/seam or an explicit override that names a backend
    not valid for the install's cloud, so a bad config fails closed instead of
    half-breaking a running install.
    """


def _require_cloud(cloud_provider: str) -> None:
    if cloud_provider not in POLICY:
        raise InvalidBackendError(f"Unknown cloud_provider '{cloud_provider}'. Supported: {sorted(POLICY)}.")


def _require_seam(seam: str) -> None:
    if seam not in SEAMS:
        raise InvalidBackendError(f"Unknown seam '{seam}'. Known seams: {sorted(SEAMS)}.")


def valid_backends(cloud_provider: str, seam: str) -> frozenset[str]:
    """The backends valid for ``seam`` on ``cloud_provider``: the cloud's own."""
    _require_cloud(cloud_provider)
    _require_seam(seam)
    return frozenset({POLICY[cloud_provider][seam]})


def is_valid_combo(cloud_provider: str, seam: str, backend: str) -> bool:
    """True if ``backend`` is a valid choice for ``seam`` on ``cloud_provider``."""
    return backend in valid_backends(cloud_provider, seam)


def resolve(cloud_provider: str, seam: str, override: str | None = None) -> str:
    """Pure resolution: a valid per-seam override wins, else the policy default.

    Fails closed: an override naming a backend invalid for
    ``(cloud_provider, seam)`` raises ``InvalidBackendError``. An empty or ``None``
    override is treated as unset.
    """
    _require_cloud(cloud_provider)
    _require_seam(seam)
    if override:
        if not is_valid_combo(cloud_provider, seam, override):
            raise InvalidBackendError(
                f"Backend '{override}' is not valid for seam '{seam}' on a "
                f"'{cloud_provider}' install. Valid: {sorted(valid_backends(cloud_provider, seam))}."
            )
        return override
    return POLICY[cloud_provider][seam]


def cloud_of(seam: str, backend: str | None) -> str:
    """The cloud whose ``seam`` defaults to ``backend`` (the policy read in reverse); the default cloud for a
    backend no cloud names. The one mapping from a backend to its cloud: nothing keeps a second copy."""
    _require_seam(seam)
    return next((cloud for cloud, seams in POLICY.items() if seams[seam] == backend), DEFAULT_CLOUD_PROVIDER)


def seam_backend(cloud_provider: str | None, seam: str) -> str:
    """The policy's backend for ``seam`` on ``cloud_provider`` (the default cloud's for an unknown or unset one)."""
    return resolve(cloud_provider if cloud_provider in POLICY else DEFAULT_CLOUD_PROVIDER, seam)


async def get_cloud_provider(session: AsyncSession) -> str:
    """Read the install's cloud_provider from platform_config (default gcp)."""
    value = await PlatformConfigService.get(session, CLOUD_PROVIDER_KEY)
    return value or DEFAULT_CLOUD_PROVIDER


async def resolve_backend(session: AsyncSession, seam: str) -> str:
    """Resolve the active backend for ``seam`` from platform_config.

    Reads ``cloud_provider`` (default gcp) and the optional per-seam override
    ``<seam>_backend``, then applies the pure policy. Behavior-preserving on a GCP
    install: returns each seam's current hard-default backend.
    """
    cfg = await PlatformConfigService.get_many(session, [CLOUD_PROVIDER_KEY, f"{seam}_backend"])
    cloud_provider = cfg.get(CLOUD_PROVIDER_KEY) or DEFAULT_CLOUD_PROVIDER
    override = cfg.get(f"{seam}_backend")
    return resolve(cloud_provider, seam, override)


# --- Installation identity and the resolved-backend cache -------------------------
#
# cloud_provider is immutable for the life of the install, so each seam's backend
# can be resolved once at startup and cached. The startup ``cloud_identity`` step
# loads it right after the schema gate (and the registry reloads it during adapter
# init), so sessionless factory call sites (secrets, billing, iam, messaging,
# log_sink) read their backend synchronously via backend_for.
#
# Precedence: a stored cloud_provider row; else the optional BIOAF_CLOUD_PROVIDER
# bootstrap setting; else the GCP compatibility default. Before the database (an
# unloaded cache) the bootstrap value, when set, is honored so a known AWS install
# is never silently treated as GCP.

IdentitySource = Literal["persisted", "bootstrap", "default"]


@dataclass(frozen=True)
class InstallationIdentity:
    """Which cloud this installation is, and where that answer came from. Holds no credential material."""

    cloud: str
    source: IdentitySource
    # The optional bootstrap value as configured, kept for diagnostics when it differs from the stored cloud.
    bootstrap_cloud: str | None = None


_resolved_backends: dict[str, str] = {}
_resolved_identity: InstallationIdentity | None = None
# The (bootstrap, stored) conflict already reported in this lifespan: startup and the registry both load.
_reported_conflict: tuple[str, str] | None = None


def bootstrap_cloud() -> str | None:
    """The optional BIOAF_CLOUD_PROVIDER value (already validated by settings), or None when unset."""
    from app.config import settings

    value = getattr(settings, "cloud_provider", "") or ""
    return value if value in POLICY else None


def _identity_from(stored: str | None) -> InstallationIdentity:
    bootstrap = bootstrap_cloud()
    if stored:
        _require_cloud(stored)
        return InstallationIdentity(stored, "persisted", bootstrap)
    if bootstrap:
        return InstallationIdentity(bootstrap, "bootstrap", bootstrap)
    return InstallationIdentity(DEFAULT_CLOUD_PROVIDER, "default", None)


def installation_identity() -> InstallationIdentity:
    """The resolved identity once loaded; before that, the bootstrap value or the GCP default."""
    return _resolved_identity or _identity_from(None)


def backend_for(seam: str) -> str:
    """Synchronously read a seam's resolved backend (cached at startup).

    Before the cache loads (pre-DB bootstrap, local dev, or tests that never call
    ``load_resolved_backends``) it falls back to the bootstrap cloud's policy when
    BIOAF_CLOUD_PROVIDER is set, else the gcp policy default, so call sites behave
    exactly as before on GCP.
    """
    _require_seam(seam)
    if seam in _resolved_backends:
        return _resolved_backends[seam]
    return POLICY[installation_identity().cloud][seam]


def reset_resolved_backends() -> None:
    """Clear the resolved identity and backend cache (registry reset, lifespan unwind, test isolation)."""
    global _resolved_backends, _resolved_identity, _reported_conflict
    _resolved_backends = {}
    _resolved_identity = None
    _reported_conflict = None


async def load_resolved_backends(session: AsyncSession) -> None:
    """Resolve the identity and every seam's backend, then publish both at once.

    Reads ``cloud_provider`` and all per-seam overrides in one query, then applies
    the pure policy per seam. An invalid stored cloud or override raises here, so a
    bad config fails closed at startup rather than at first use, and nothing is
    published on failure: an earlier successful resolution stays as it was.
    """
    global _resolved_backends, _resolved_identity, _reported_conflict
    keys = [CLOUD_PROVIDER_KEY] + [f"{seam}_backend" for seam in SEAMS]
    cfg = await PlatformConfigService.get_many(session, keys)
    identity = _identity_from(cfg.get(CLOUD_PROVIDER_KEY) or None)
    backends = {seam: resolve(identity.cloud, seam, cfg.get(f"{seam}_backend")) for seam in SEAMS}
    conflict = (identity.bootstrap_cloud, identity.cloud) if identity.bootstrap_cloud else None
    if (
        identity.source == "persisted"
        and conflict is not None
        and identity.bootstrap_cloud != identity.cloud
        and conflict != _reported_conflict
    ):
        _reported_conflict = conflict
        # Both values are non-secret cloud names. The stored value is authoritative; the operator reconciles the
        # host setting (docker/.env) when it is stale.
        logger.warning(
            "BIOAF_CLOUD_PROVIDER=%s differs from the stored cloud_provider=%s; using the stored value. "
            "Correct or remove BIOAF_CLOUD_PROVIDER in docker/.env.",
            identity.bootstrap_cloud,
            identity.cloud,
        )
    _resolved_backends = backends
    _resolved_identity = identity
