"""GCS bucket public-access prevention, for buckets Terraform does not manage.

The foundation bucket guard (``app.services.foundation_bucket_guard``) calls these to enforce the
one setting on the Terraform state and backup buckets that bootstrap created outside Terraform's
state. Credentials are the VM's application default credentials (the bioaf-app service account).

The GCS API addresses a bucket by name alone, whatever project the client was built for, so a
bucket is changed only when its owning project number matches the one the caller expects. Every
call carries a bounded request timeout and retry budget: this is optional hardening and must never
stall on a slow or unavailable API.
"""

from __future__ import annotations

import urllib.error
import urllib.request

ENFORCED = "enforced"
REQUEST_TIMEOUT_SECONDS = 10.0
RETRY_BUDGET_SECONDS = 20.0
_METADATA_TIMEOUT_SECONDS = 2.0
_METADATA = "http://metadata.google.internal/computeMetadata/v1/project/"


def storage_client(project_id: str):
    from google.cloud import storage

    return storage.Client(project=project_id)


def _retry():
    from google.cloud.storage.retry import DEFAULT_RETRY

    return DEFAULT_RETRY.with_timeout(RETRY_BUDGET_SECONDS)


def _read_metadata(path: str) -> str | None:
    request = urllib.request.Request(_METADATA + path, headers={"Metadata-Flavor": "Google"})
    try:
        with urllib.request.urlopen(request, timeout=_METADATA_TIMEOUT_SECONDS) as response:
            return response.read().decode().strip() or None
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
        return None


def vm_project() -> tuple[str, str] | None:
    """The (project id, project number) of the project this VM runs in, from the GCE metadata
    server; None off GCE or when either value cannot be read."""
    project_id = _read_metadata("project-id")
    number = _read_metadata("numeric-project-id") if project_id else None
    return (project_id, number) if project_id and number else None


def enforce_public_access_prevention(client, name: str, expected_project_number: str) -> str:
    """Set ``public_access_prevention`` to enforced on one bucket owned by the expected project,
    and read it back.

    Returns ``already_enforced``, ``enforced``, ``refused: ...`` (owner unknown or another
    project's: nothing changed), or ``failed: read back ...``. The patch carries the
    metageneration it read, so a bucket changed in between is not overwritten.
    """
    budget = {"timeout": REQUEST_TIMEOUT_SECONDS, "retry": _retry()}
    bucket = client.get_bucket(name, **budget)
    owner = getattr(bucket, "project_number", None)
    if owner is None:
        return "refused: the bucket's owning project is not reported"
    if str(owner) != str(expected_project_number):
        return f"refused: owned by project {owner}, not this installation's project {expected_project_number}"
    if bucket.iam_configuration.public_access_prevention == ENFORCED:
        return "already_enforced"
    bucket.iam_configuration.public_access_prevention = ENFORCED
    bucket.patch(if_metageneration_match=bucket.metageneration, **budget)
    bucket.reload(**budget)
    if bucket.iam_configuration.public_access_prevention != ENFORCED:
        return f"failed: read back {bucket.iam_configuration.public_access_prevention!r}"
    return ENFORCED
