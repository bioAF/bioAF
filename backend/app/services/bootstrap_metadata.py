"""Bootstrap-time GCE metadata reads.

The installer attaches the bioaf-bootstrap SA email to the VM's instance
metadata so the backend can persist it to platform_config on first startup
without a separate config-write step. This avoids putting deployment-time
state in code paths the user must run later.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.cloud_provider import CLOUD_PROVIDER_KEY, DEFAULT_CLOUD_PROVIDER, SUPPORTED_CLOUD_PROVIDERS
from app.platform.platform_config_service import PlatformConfigService

logger = logging.getLogger("bioaf.bootstrap_metadata")

_METADATA_URL = "http://metadata.google.internal/computeMetadata/v1/instance/attributes/bioaf_bootstrap_sa_email"
_ATTACHED_SA_URL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/email"
_METADATA_TIMEOUT_SECONDS = 2.0

# cloud_provider identity discovery (Stage 1b). The installer stamps an explicit
# value into VM metadata; if absent, the host is auto-detected. Both clouds expose
# a metadata service at 169.254.169.254, told apart by protocol: GCE answers the
# Metadata-Flavor: Google header, EC2 answers the IMDSv2 token handshake.
_CLOUD_PROVIDER_ATTR_URL = "http://metadata.google.internal/computeMetadata/v1/instance/attributes/bioaf_cloud_provider"
_IMDS_TOKEN_URL = "http://169.254.169.254/latest/api/token"  # link-local IMDS endpoint
_IMDS_TOKEN_TTL_HEADER = {"X-aws-ec2-metadata-token-ttl-seconds": "21600"}
_GCE_PROBE_URL = "http://169.254.169.254/computeMetadata/v1/project/project-id"
_GOOGLE_FLAVOR = {"Metadata-Flavor": "Google"}

# Metadata is a bounded fallback and consistency signal (plan step 05): every probe goes only to the fixed
# endpoint it names, bypasses any configured proxy, does not follow redirects, and reads at most this many bytes.
_METADATA_MAX_BYTES = 4096
# Cloud discovery (explicit attribute, GCE probe, EC2 probe) as a whole: one attempt per endpoint, each bounded by
# _METADATA_TIMEOUT_SECONDS, all within this total. No retry loop.
_DISCOVERY_BUDGET_SECONDS = 8.0
_monotonic = time.monotonic
# An IMDSv2 session token: an opaque base64-style string. Anything else (an HTML page, an empty body) is not EC2.
_IMDS_TOKEN = re.compile(r"[A-Za-z0-9_\-+/=]{16,1024}")

_discovery_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "bioaf_metadata_discovery_deadline", default=None
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: a metadata probe must never become a request to another endpoint."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 - urllib hook
        return None


# No ProxyHandler entries: HTTP(S)_PROXY in the environment is ignored for metadata probes.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


@dataclass(frozen=True)
class MetadataResponse:
    status: int
    headers: Mapping[str, str]  # lower-cased names
    body: bytes


def _metadata_request(
    url: str, *, method: str = "GET", headers: Mapping[str, str] | None = None, timeout: float | None = None
) -> MetadataResponse | None:
    """One bounded request to a fixed metadata endpoint, or None (unreachable, non-2xx, redirect, oversized)."""
    req = urllib.request.Request(url, method=method, headers=dict(headers or {}))
    try:
        with _OPENER.open(req, timeout=timeout or _METADATA_TIMEOUT_SECONDS) as resp:
            body = resp.read(_METADATA_MAX_BYTES + 1)
            if len(body) > _METADATA_MAX_BYTES:
                return None
            return MetadataResponse(resp.status, {k.lower(): v for k, v in resp.headers.items()}, body)
    except Exception:
        # Any failure (unreachable, refused redirect, non-2xx, malformed HTTP, timeout) means "no answer": the
        # probe is an optional signal and its caller applies the resolution rules.
        return None


@contextmanager
def _discovery_budget() -> Iterator[None]:
    """Bound every probe made inside the block (this task and threads started from it) to one total budget."""
    token = _discovery_deadline.set(_monotonic() + _DISCOVERY_BUDGET_SECONDS)
    try:
        yield
    finally:
        _discovery_deadline.reset(token)


def _probe(url: str, **kwargs) -> MetadataResponse | None:
    """A metadata request within the per-request timeout and any remaining discovery budget."""
    timeout = _METADATA_TIMEOUT_SECONDS
    deadline = _discovery_deadline.get()
    if deadline is not None:
        remaining = deadline - _monotonic()
        if remaining <= 0:
            return None
        timeout = min(timeout, remaining)
    return _metadata_request(url, timeout=timeout, **kwargs)


def _read_metadata_attribute(url: str = _METADATA_URL) -> str | None:
    """Synchronously read a GCE VM-metadata attribute. Returns None when absent or not from GCE's server."""
    response = _probe(url, headers=_GOOGLE_FLAVOR)
    if response is None or response.status != 200 or response.headers.get("metadata-flavor") != "Google":
        return None
    try:
        value = response.body.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return value or None


async def get_attached_sa_email() -> str | None:
    """Return the email of the SA attached to this VM, or None when off-GCE."""
    return await asyncio.to_thread(_read_metadata_attribute, _ATTACHED_SA_URL)


async def persist_bootstrap_sa_from_metadata(session: AsyncSession) -> bool:
    """Read bioaf_bootstrap_sa_email from VM metadata and upsert to platform_config.

    Returns True if a value was persisted (or already present), False if the
    metadata server is unreachable or the attribute is unset (e.g. running
    outside of GCE).

    Idempotent: leaves an existing row untouched.
    """
    existing = await PlatformConfigService.get(session, "gcp_bootstrap_sa_email")
    if existing:
        return True

    email = await asyncio.to_thread(_read_metadata_attribute)
    if not email:
        return False

    await PlatformConfigService.set(session, "gcp_bootstrap_sa_email", email)
    await session.commit()
    logger.info("Persisted gcp_bootstrap_sa_email from VM metadata: %s", email)
    return True


async def persist_app_sa_from_metadata(session: AsyncSession) -> bool:
    """Read the VM's attached SA (bioaf-app) and upsert it to platform_config.

    The runtime data-plane SA email is needed by Terraform so it can grant that
    identity read access to project resources the backend queries (e.g. the
    BigQuery billing export dataset; see ADR-028). The installer does not write
    it to platform_config, so the backend resolves it from the metadata server
    on startup.

    Returns True if a value was persisted (or already present), False if the
    metadata server is unreachable or the attribute is unset (e.g. running
    outside of GCE).

    Idempotent: leaves an existing row untouched.
    """
    existing = await PlatformConfigService.get(session, "bioaf_app_sa_email")
    if existing:
        return True

    email = await get_attached_sa_email()
    if not email:
        return False

    await PlatformConfigService.set(session, "bioaf_app_sa_email", email)
    await session.commit()
    logger.info("Persisted bioaf_app_sa_email from VM metadata: %s", email)
    return True


def _read_explicit_cloud_provider() -> str | None:
    """Read the intended cloud: the optional ``BIOAF_CLOUD_PROVIDER`` setting, else the GCE attribute.

    The setting is the host-configuration handoff the installers write before first startup (validated by
    settings, so it is ``gcp``, ``aws`` or absent); it needs no metadata access, which is how an EC2 install is
    identified when IMDS is unavailable. Without it, the installer-stamped ``bioaf_cloud_provider`` GCE metadata
    attribute is read; on EC2 that returns None and auto-detection applies.
    """
    from app.platform.cloud_provider import bootstrap_cloud

    return bootstrap_cloud() or _read_metadata_attribute(_CLOUD_PROVIDER_ATTR_URL)


def _is_gce() -> bool:
    """True if the GCE metadata server answers, with its ``Metadata-Flavor: Google`` response header."""
    response = _probe(_GCE_PROBE_URL, headers=_GOOGLE_FLAVOR)
    return response is not None and response.status == 200 and response.headers.get("metadata-flavor") == "Google"


def _is_ec2_imdsv2() -> bool:
    """True if the host answers the EC2 IMDSv2 token handshake.

    The PUT-token handshake is unique to EC2 (GCE does not implement it), so a
    successful token response reliably identifies an EC2 instance with no risk of
    a GCE false positive.
    """
    response = _probe(_IMDS_TOKEN_URL, method="PUT", headers=_IMDS_TOKEN_TTL_HEADER)
    if response is None or response.status != 200:
        return False
    try:
        token = response.body.decode("ascii").strip()
    except UnicodeDecodeError:
        return False
    return bool(_IMDS_TOKEN.fullmatch(token))


def _detect_cloud_provider() -> str | None:
    """Auto-detect the host cloud by metadata protocol: ``gcp`` | ``aws`` | None.

    The two probes are mutually exclusive; GCE is checked first. Returns None when
    neither answers (on-prem / local dev / IMDS disabled), in which case the caller
    leaves cloud_provider unset and the policy defaults to gcp.
    """
    if _is_gce():
        return "gcp"
    if _is_ec2_imdsv2():
        return "aws"
    return None


def _reconcile(explicit: str | None, detected: str | None) -> str | None:
    """Combine the explicit (installer) and detected (probe) signals.

    Explicit wins: it states the cloud the install is INTENDED for, while
    detection only reports the metal the process happens to run on. An
    unrecognized explicit value (installer typo) is ignored in favor of detection;
    a disagreement between a valid explicit value and detection is logged but the
    explicit value is trusted.
    """
    if explicit and explicit not in SUPPORTED_CLOUD_PROVIDERS:
        logger.warning(
            "Ignoring unrecognized explicit cloud_provider=%r (supported: %s)",
            explicit,
            SUPPORTED_CLOUD_PROVIDERS,
        )
        explicit = None
    if explicit:
        if detected and detected != explicit:
            logger.warning(
                "cloud_provider mismatch: installer stamped %s but host detected as %s; trusting the explicit value.",
                explicit,
                detected,
            )
        return explicit
    return detected


async def persist_cloud_provider(session: AsyncSession) -> bool:
    """Resolve and persist the install's cloud_provider on first boot.

    Hybrid discovery: an explicit installer-stamped value is authoritative;
    auto-detection (GCE metadata vs EC2 IMDSv2) is the fallback and a consistency
    check. The value is IMMUTABLE: an existing row is never overwritten (moving
    clouds is a new deployment, not a config flip). Returns True if a value is set
    (or already present), False if neither explicit nor detected, in which case it
    is left unset and the policy defaults to gcp downstream.
    """
    existing = await PlatformConfigService.get(session, CLOUD_PROVIDER_KEY)
    if existing:
        return True

    with _discovery_budget():
        # to_thread copies this context, so the probes in the worker threads share the one deadline.
        explicit = await asyncio.to_thread(_read_explicit_cloud_provider)
        detected = await asyncio.to_thread(_detect_cloud_provider)
    resolved = _reconcile(explicit, detected)
    if resolved is None:
        logger.info(
            "cloud_provider unset and undetected; leaving unset (defaults to %s downstream).",
            DEFAULT_CLOUD_PROVIDER,
        )
        return False

    await PlatformConfigService.set(session, CLOUD_PROVIDER_KEY, resolved)
    await session.commit()
    logger.info("Persisted cloud_provider=%s (explicit=%s detected=%s).", resolved, explicit, detected)
    return True


async def persist_bootstrap_aws_target(session: AsyncSession) -> bool:
    """Fill absent ``aws_account_id`` / ``aws_region`` rows from the optional bootstrap settings.

    Fill-only: a stored value is never overwritten, so a later configuration edit or prefill write stays
    authoritative and a stale host setting cannot undo it. Returns True when a row was written.
    """
    from app.config import settings

    wanted = {"aws_account_id": settings.aws_account_id, "aws_region": settings.aws_region}
    wanted = {key: value for key, value in wanted.items() if value}
    if not wanted:
        return False
    stored = await PlatformConfigService.get_many(session, list(wanted))
    missing = {key: value for key, value in wanted.items() if not stored.get(key)}
    for key, value in missing.items():
        await PlatformConfigService.set(session, key, value)
    if missing:
        await session.commit()
        logger.info("Filled absent AWS target settings from bootstrap configuration: %s", sorted(missing))
    return bool(missing)
