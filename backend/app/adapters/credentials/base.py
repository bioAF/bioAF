"""CredentialsProvider: the BAL seam for resolving cloud credentials (Stage 3c).

A platform-substrate provider (Tier B in the target architecture): how the app
authenticates to its cloud. GCP resolves Application Default Credentials, SA-key
JSON, and SA impersonation; AWS would resolve STS / assume-role / instance
profile. The service layer must name no cloud, so every credential shape the
services need is exposed here as a backend-neutral method:

- ``load_credentials``: a credentials object to hand to a cloud client library.
- ``bearer_token``: a fresh access-token string for a REST Authorization header.
- ``build_subprocess_env``: env vars (plus cleanup) for a subprocess such as
  Terraform.
- ``is_permission_denied``: classify a cloud exception as access-denied without
  the caller importing the cloud SDK's exception type.
- ``credential_failure_kind``: the existing narrow ``auth`` / ``timeout`` / ``transport``
  classification callers map to their responses.
- ``failure_category``: the richer internal category (adds ``denied``, ``unavailable``,
  ``unsupported``) for safe diagnostics; it never changes a caller's public contract.

A backend that cannot provide a shape (an AWS install has no Google bearer token,
scopes, key JSON or impersonation) raises ``UnsupportedCredentialCapability``
before any request is made, rather than silently ignoring the option.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from enum import StrEnum
from typing import Any, Callable, Coroutine


class CredentialFailureCategory(StrEnum):
    """Why a credential or credentialed call failed, safe to log and to map onto a caller's response."""

    AUTH = "auth"  # credentials missing, malformed, expired or rejected
    DENIED = "denied"  # authenticated, but the principal lacks permission
    TIMEOUT = "timeout"
    TRANSPORT = "transport"  # the credential or identity service could not be reached
    UNAVAILABLE = "unavailable"  # the credential source produced nothing; may be temporary (metadata outage)
    UNSUPPORTED = "unsupported"  # the caller asked this backend for a capability it does not have


_KIND_CATEGORIES = {
    "auth": CredentialFailureCategory.AUTH,
    "timeout": CredentialFailureCategory.TIMEOUT,
    "transport": CredentialFailureCategory.TRANSPORT,
}


class UnsupportedCredentialCapability(Exception):
    """A caller requested a credential capability the installation's backend does not provide.

    A programming error in the caller's capability selection (for example a Google-only token requested on an
    AWS installation), raised before any provider request. The message names the backend and capability only.
    """

    def __init__(self, backend: str, capability: str) -> None:
        super().__init__(f"The {backend} credentials provider does not support {capability}.")
        self.backend = backend
        self.capability = capability


class CredentialAcquisitionError(Exception):
    """Credentials could not be acquired within budget. Carries only a safe category, never provider text."""

    def __init__(self, category: CredentialFailureCategory, exception_type: str | None = None) -> None:
        super().__init__(f"Credential acquisition failed ({category.value}).")
        self.category = category
        self.exception_type = exception_type


# Sentinel for load_credentials(impersonate_target=...): "derive the target from
# config" (the default), as distinct from an explicit None (no impersonation) or
# an explicit SA email. Lives on the seam so callers never touch the GCP-internal
# sentinel.
USE_DEFAULT_IMPERSONATION: Any = object()


class CredentialsProvider(ABC):
    """Resolve cloud credentials for the app in the shapes the service layer needs."""

    @abstractmethod
    def load_credentials(
        self,
        config: dict[str, Any],
        *,
        scopes: list[str] | None = None,
        impersonate_target: Any = USE_DEFAULT_IMPERSONATION,
        key_json: str | None = None,
        lifetime: int | None = None,
    ) -> Any:
        """Return a credentials object for a cloud client library.

        ``impersonate_target`` defaults to ``USE_DEFAULT_IMPERSONATION`` (derive
        from config); pass ``None`` for no impersonation or an explicit principal
        to impersonate a named identity. ``scopes`` / ``key_json`` / ``lifetime``
        override the defaults for the few callers that need them.
        """

    @abstractmethod
    def bearer_token(self, credentials: Any) -> str:
        """Refresh ``credentials`` and return a fresh access-token string.

        For callers that hit a cloud REST API directly and need a
        ``Authorization: Bearer <token>`` header.
        """

    @abstractmethod
    async def build_subprocess_env(
        self, config: dict[str, Any]
    ) -> tuple[dict[str, str], Callable[[], Coroutine[Any, Any, None]]]:
        """Build ``(env, cleanup)`` for a credentialed subprocess (e.g. Terraform).

        ``env`` is merged into the subprocess environment; ``cleanup`` is an async
        callable that removes any temporary files the env references.
        """

    @abstractmethod
    def is_permission_denied(self, exc: BaseException) -> bool:
        """True if ``exc`` is the backend's access-denied error.

        Lets a caller branch on permission-denied without importing the cloud
        SDK's exception type.
        """

    @abstractmethod
    def credential_failure_kind(self, exc: BaseException) -> str | None:
        """Classify a credential-library failure without the caller importing its SDK.

        Returns ``"auth"`` (credentials missing, malformed, or rejected), ``"timeout"``,
        ``"transport"`` (could not reach the token service), or ``None`` when ``exc`` is not a
        credential-library failure.
        """

    def failure_category(self, exc: BaseException) -> CredentialFailureCategory | None:
        """The internal category of ``exc``, or None when it is not a credential or permission failure."""
        if isinstance(exc, UnsupportedCredentialCapability):
            return CredentialFailureCategory.UNSUPPORTED
        if isinstance(exc, CredentialAcquisitionError):
            return exc.category
        if self.is_permission_denied(exc):
            return CredentialFailureCategory.DENIED
        kind = self.credential_failure_kind(exc)
        return _KIND_CATEGORIES.get(kind) if kind else None
