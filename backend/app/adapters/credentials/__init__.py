"""Credentials provider factory (Stage 3c; AWS in plan step 05).

The backend-aware seam for resolving cloud credentials. Selected from
``cloud_provider`` like the other substrate seams: ``get_credentials_provider``
reads the resolved installation identity (``backend_for('credentials')``), which
honors a known bootstrap cloud before the database and defaults to GCP only when
no cloud is known.

Google-only callers (Sheets, Cloud Build REST, GKE, BigQuery, GCP validation) use
``get_google_credentials_provider`` instead: their token and error semantics are
Google's whatever cloud hosts the installation.
"""

from __future__ import annotations

from app.adapters.credentials.base import CredentialsProvider
from app.exceptions import ValidationError

VALID_CREDENTIALS_BACKENDS = ("gcp", "aws")
DEFAULT_CREDENTIALS_BACKEND = "gcp"


def create_credentials_provider(backend: str = DEFAULT_CREDENTIALS_BACKEND) -> CredentialsProvider:
    """Instantiate the credentials provider for ``backend`` (default GCP)."""
    if backend not in VALID_CREDENTIALS_BACKENDS:
        raise ValidationError(f"Unknown credentials backend '{backend}'. Valid options: {VALID_CREDENTIALS_BACKENDS}")
    if backend == "aws":
        from app.adapters.credentials.aws import AwsCredentialsProvider

        return AwsCredentialsProvider()
    from app.adapters.credentials.gcp import GcpCredentialsProvider

    return GcpCredentialsProvider()


def get_credentials_provider() -> CredentialsProvider:
    """Resolve the credentials provider for this installation's cloud.

    Reads the resolved-backend cache (loaded right after the schema gate); before
    it loads, a known bootstrap cloud (BIOAF_CLOUD_PROVIDER) is honored, else the
    GCP default, so behavior is unchanged on a GCP install.
    """
    from app.platform.cloud_provider import backend_for

    return create_credentials_provider(backend_for("credentials"))


def get_google_credentials_provider() -> CredentialsProvider:
    """The Google credentials provider, for Google-only adapters and integrations on any installation cloud."""
    return create_credentials_provider("gcp")
