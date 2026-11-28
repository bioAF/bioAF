"""Enforce public-access prevention on the GCP foundation buckets during the update (plan 04A).

Bootstrap creates the Terraform state and backup buckets with temporary local state, so no
Terraform plan can change them (and a foundation plan that would recreate them is refused). The
backend applies the one setting itself, from an owned background job that starts shortly after the
backend does (``foundation-bucket-guard`` in ``app.tasks.jobs``), so it never delays serving:

- only the two names recorded in platform_config at bootstrap, and only ``bioaf-*`` names (the app
  service account's storage grant is conditioned on that prefix);
- only a bucket whose owning project number matches this installation's, known independently of
  the bucket: from the VM's metadata server (whose project id must be the recorded
  ``gcp_project_id``) and from the owner recorded for the application buckets. With neither known,
  or with the two disagreeing, nothing is touched;
- only ``public_access_prevention``, patched with the metageneration it read, then read back, each
  call on a bounded timeout and retry budget;
- nothing on AWS, before initialization, or in simulated mode.

A failure, or a refusal, is logged as a warning on every pass and retried on the next one, so
unfinished hardening stays visible. Success is logged once per process. Enforcement is a pure
tightening: bioAF never grants public access, and signed URLs keep working.
"""

from __future__ import annotations

import asyncio

from app.adapters.storage import gcs_public_access
from app.logging_config import get_app_logger
from app.platform.platform_config_service import PlatformConfigService

logger = get_app_logger(__name__)

BUCKET_KEYS = ("terraform_state_bucket", "backups_bucket_name")

# Buckets whose success has been logged by this process (a failure is logged on every pass).
_reported: dict[str, str] = {}


def _simulated() -> bool:
    from app.config import settings
    from app.settings_contract import is_simulated

    return is_simulated(settings.compute_mode)


def _storage_client(project_id: str):
    """The seam tests replace. ADC is the VM's bioaf-app service account."""
    return gcs_public_access.storage_client(project_id)


def _vm_project() -> tuple[str, str] | None:
    """The seam tests replace: the VM's (project id, project number) from GCE metadata."""
    return gcs_public_access.vm_project()


def _expected_owner(project_id: str, vm: tuple[str, str] | None, recorded: str | None) -> tuple[str | None, str]:
    """This installation's project number, or None with the reason it cannot be trusted."""
    known: set[str] = set()
    if vm is not None:
        vm_project_id, vm_number = vm
        if vm_project_id != project_id:
            return None, f"this VM runs in project {vm_project_id}, not the recorded project {project_id}"
        known.add(str(vm_number))
    if recorded:
        known.add(str(recorded))
    if not known:
        return None, "this installation's project number is unknown (no VM metadata and no recorded bucket owner)"
    if len(known) > 1:
        return None, f"this installation's project number is ambiguous ({', '.join(sorted(known))})"
    return known.pop(), ""


async def _recorded_inputs(factory) -> tuple[str, list[str], str | None] | None:
    """Read what the pass needs, then release the session before any network call."""
    from app.platform.cloud_provider import get_cloud_provider
    from app.services.storage_identity import installation_owner

    async with factory() as session:
        if await get_cloud_provider(session) != "gcp":
            return None
        if await PlatformConfigService.get(session, "terraform_initialized") != "true":
            return None
        project_id = await PlatformConfigService.get(session, "gcp_project_id")
        names = [n for n in [await PlatformConfigService.get(session, k) for k in BUCKET_KEYS] if n]
        recorded_owner = await installation_owner(session)
    if not project_id or not names:
        return None
    return project_id, names, recorded_owner


def _report(name: str, outcome: str) -> None:
    if outcome.startswith(("failed", "refused")):
        _reported.pop(name, None)
        logger.warning("Public-access prevention not enforced on foundation bucket %s: %s", name, outcome)
    elif _reported.get(name) != outcome:
        _reported[name] = outcome
        logger.info("Foundation bucket %s public-access prevention: %s", name, outcome)


async def reconcile(factory) -> dict[str, str]:
    """One pass over the recorded foundation buckets; returns each bucket's outcome."""
    if _simulated():
        return {}
    inputs = await _recorded_inputs(factory)
    if inputs is None:
        return {}
    project_id, names, recorded_owner = inputs

    vm = await asyncio.to_thread(_vm_project)
    expected, why = _expected_owner(project_id, vm, recorded_owner)

    client = None
    results: dict[str, str] = {}
    for name in names:
        if not name.startswith("bioaf-"):
            results[name] = "refused: not a bioaf- bucket"
        elif expected is None:
            results[name] = f"refused: {why}"
        else:
            try:
                if client is None:
                    client = await asyncio.to_thread(_storage_client, project_id)
                results[name] = await asyncio.to_thread(
                    gcs_public_access.enforce_public_access_prevention, client, name, expected
                )
            except Exception as exc:  # noqa: BLE001 - reported per bucket; the next pass retries
                results[name] = f"failed: {exc}"
        _report(name, results[name])
    return results
