"""AwsCredentialsProvider: the AWS realization of the Credentials seam (plan step 05).

The backend's production identity is the EC2 instance profile the installer attaches (``bioaf-app``), resolved by
the SDK's standard credential chain. This provider owns how the app obtains that identity:

- ``load_credentials`` returns a ``boto3.Session`` whose credentials are the SDK's refreshable instance-role
  credentials. Nothing is frozen: each use sees the current rotation, and no key/token tuple outlives an operation.
- ``client`` builds an SDK client with bounded connect/read timeouts and standard retries.
- ``acquire`` resolves the credentials once, off the event loop and within budget, and reports the credential
  source; it is the bounded proof-of-availability for validation paths.
- ``build_subprocess_env`` gives a child (Terraform) its region only. The child resolves the same instance
  profile itself and refreshes for its whole lifetime; expiring key material is never injected.

Google-only shapes (OAuth scopes, key JSON, impersonation, bearer tokens) raise
``UnsupportedCredentialCapability``. No role assumption, static key collection or arbitrary credential endpoint is
introduced: the standard chain is used as it is.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Coroutine

from botocore import exceptions as _boto_exc

from app.adapters.credentials.blocking import SingleFlightBlocking
from app.adapters.credentials.base import (
    USE_DEFAULT_IMPERSONATION,
    CredentialAcquisitionError,
    CredentialFailureCategory,
    CredentialsProvider,
    UnsupportedCredentialCapability,
)

# The region a credentialed child gets when none is configured (the existing Terraform default).
DEFAULT_SUBPROCESS_REGION = "us-east-1"

# Error codes for credentials that were presented but rejected or expired (not a permission decision).
_AUTH_ERROR_CODES = frozenset(
    {
        "ExpiredToken",
        "ExpiredTokenException",
        "InvalidClientTokenId",
        "UnrecognizedClientException",
        "SignatureDoesNotMatch",
        "InvalidToken",
        "IncompleteSignature",
        "AuthFailure",
        "RequestExpired",
    }
)
_DENIED_ERROR_CODES = frozenset(
    {
        "AccessDenied",
        "AccessDeniedException",
        "UnauthorizedOperation",
        "UnauthorizedAccess",
        "Forbidden",
        "AuthorizationError",
    }
)


# One owned, single-flight runner for instance-profile acquisition (keyed by region).
acquisitions = SingleFlightBlocking("aws-credential-acquisition")


@dataclass(frozen=True)
class AwsCredentialBudgets:
    """Fixed bounds for the AWS acquisition and validation paths (plan step 05 reliability table)."""

    # Per instance-metadata request. Whole seconds: botocore truncates this setting to an integer, so a fraction
    # below one would become an invalid zero timeout.
    metadata_timeout: int = 2
    metadata_attempts: int = 1
    acquisition_seconds: float = 8.0  # overall credential acquisition
    sts_connect_timeout: float = 2.0
    sts_read_timeout: float = 5.0
    sts_total_max_attempts: int = 2  # standard-mode retries, attempts including the first
    validation_seconds: float = 20.0  # STS validation including credential acquisition


@dataclass(frozen=True)
class AwsCredentialContext:
    """A resolved, refreshable AWS credential context. Holds the session, never a key snapshot."""

    session: Any  # boto3.Session
    region: str | None
    source: str  # the SDK's credential method, e.g. "iam-role"


def _error_code(exc: BaseException) -> str | None:
    if isinstance(exc, _boto_exc.ClientError):
        return str(exc.response.get("Error", {}).get("Code") or "") or None
    return None


def _status(exc: BaseException) -> int | None:
    if isinstance(exc, _boto_exc.ClientError):
        return exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return None


class AwsCredentialsProvider(CredentialsProvider):
    """Resolve the app's AWS identity (the EC2 instance profile through the standard SDK chain)."""

    backend = "aws"

    def __init__(self, *, budgets: AwsCredentialBudgets | None = None) -> None:
        self.budgets = budgets or AwsCredentialBudgets()

    # --- sessions and clients -----------------------------------------------------------------

    def _botocore_session(self):
        import botocore.session

        session = botocore.session.Session()
        session.set_config_variable("metadata_service_timeout", self.budgets.metadata_timeout)
        session.set_config_variable("metadata_service_num_attempts", self.budgets.metadata_attempts)
        # IMDSv2 only: the installer launches the VM with HttpTokens=required, and without this the SDK falls back
        # to an unauthenticated IMDSv1 read when the token request fails.
        session.set_config_variable("ec2_metadata_v1_disabled", True)
        return session

    def session(self, region: str | None = None):
        """A new boto3 session over the standard chain with the bounded metadata settings."""
        import boto3

        return boto3.Session(botocore_session=self._botocore_session(), region_name=region or None)

    def client(self, service: str, region: str | None = None, *, session: Any = None):
        """An SDK client with the fixed connect/read timeouts and standard-mode retry bound."""
        from botocore.config import Config

        config = Config(
            connect_timeout=self.budgets.sts_connect_timeout,
            read_timeout=self.budgets.sts_read_timeout,
            retries={"mode": "standard", "total_max_attempts": self.budgets.sts_total_max_attempts},
        )
        return (session or self.session(region)).client(service, region_name=region or None, config=config)

    async def acquire(self, config: dict[str, Any]) -> AwsCredentialContext:
        """Resolve credentials once, off the event loop, within the acquisition budget.

        Raises ``CredentialAcquisitionError`` with a safe category. The budget bounds the wait; the work runs owned
        and single-flight (``acquisitions``), so a wait that gives up leaves tracked work, never a second worker.

        The session is created and resolved inside that shared work, and the context returned is the one it
        resolved: callers that join an acquisition already in flight receive the same context (the same refreshable
        session), never an unresolved session of their own labeled with another caller's result. Treat the shared
        session as read-only: create clients from it, do not change its configuration.
        """
        region = config.get("aws_region") or None

        def resolve() -> AwsCredentialContext:
            session = self.session(region)
            credentials = session.get_credentials()
            if credentials is None:
                raise _boto_exc.NoCredentialsError()
            # Forces the fetch (or a due refresh) so availability is proven; the snapshot is discarded.
            credentials.get_frozen_credentials()
            return AwsCredentialContext(
                session=session, region=region, source=str(getattr(credentials, "method", "") or "unknown")
            )

        try:
            return await acquisitions.run(region, resolve, timeout=self.budgets.acquisition_seconds)
        except TimeoutError:
            raise CredentialAcquisitionError(CredentialFailureCategory.TIMEOUT) from None
        except Exception as exc:
            category = self.failure_category(exc) or CredentialFailureCategory.UNAVAILABLE
            raise CredentialAcquisitionError(category, type(exc).__name__) from None

    # --- the seam -----------------------------------------------------------------------------

    def load_credentials(
        self,
        config: dict[str, Any],
        *,
        scopes: list[str] | None = None,
        impersonate_target: Any = USE_DEFAULT_IMPERSONATION,
        key_json: str | None = None,
        lifetime: int | None = None,
    ) -> Any:
        if scopes is not None:
            raise UnsupportedCredentialCapability(self.backend, "OAuth scopes")
        if key_json is not None:
            raise UnsupportedCredentialCapability(self.backend, "service-account key JSON")
        if lifetime is not None:
            raise UnsupportedCredentialCapability(self.backend, "token lifetimes")
        if impersonate_target is not USE_DEFAULT_IMPERSONATION and impersonate_target is not None:
            raise UnsupportedCredentialCapability(self.backend, "service-account impersonation")
        return self.session(config.get("aws_region") or None)

    def bearer_token(self, credentials: Any) -> str:
        raise UnsupportedCredentialCapability(self.backend, "OAuth bearer tokens")

    async def build_subprocess_env(
        self, config: dict[str, Any]
    ) -> tuple[dict[str, str], Callable[[], Coroutine[Any, Any, None]]]:
        region = config.get("aws_region") or DEFAULT_SUBPROCESS_REGION
        # No credential injection: the child resolves the bioaf-app instance profile itself (IMDS) and refreshes
        # it for as long as it runs. Nothing is written to disk, so cleanup has nothing to remove.
        return {"AWS_REGION": region, "AWS_DEFAULT_REGION": region}, _noop_cleanup

    def is_permission_denied(self, exc: BaseException) -> bool:
        code = _error_code(exc)
        if code is None or code in _AUTH_ERROR_CODES:
            return False
        return code in _DENIED_ERROR_CODES or _status(exc) == 403

    def credential_failure_kind(self, exc: BaseException) -> str | None:
        if isinstance(exc, (_boto_exc.ConnectTimeoutError, _boto_exc.ReadTimeoutError)):
            return "timeout"
        if isinstance(exc, _boto_exc.MetadataRetrievalError):
            return "transport"  # the instance metadata service (the token service) could not be reached
        if isinstance(exc, (_boto_exc.EndpointConnectionError, _boto_exc.ConnectionClosedError)):
            return "transport"
        if isinstance(exc, (_boto_exc.ConnectionError, _boto_exc.HTTPClientError)):
            return "transport"
        if isinstance(
            exc, (_boto_exc.NoCredentialsError, _boto_exc.PartialCredentialsError, _boto_exc.CredentialRetrievalError)
        ):
            return "auth"
        if _error_code(exc) in _AUTH_ERROR_CODES:
            return "auth"
        return None

    def failure_category(self, exc: BaseException) -> CredentialFailureCategory | None:
        # The chain producing nothing (or the instance-role fetch failing) does not prove credentials are absent:
        # a metadata outage looks the same, so it is reported as unavailable rather than rejected.
        if isinstance(
            exc, (_boto_exc.NoCredentialsError, _boto_exc.CredentialRetrievalError, _boto_exc.MetadataRetrievalError)
        ):
            return CredentialFailureCategory.UNAVAILABLE
        return super().failure_category(exc)


async def _noop_cleanup() -> None:
    return None
