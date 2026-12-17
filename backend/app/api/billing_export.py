"""BigQuery billing export setup endpoints (ADR-028).

- GET  /api/v1/infrastructure/billing-export/status    - check configuration state
- POST /api/v1/infrastructure/billing-export/enable    - create BQ dataset via Terraform
- POST /api/v1/infrastructure/billing-export/verify    - verify export data is flowing
- POST /api/v1/infrastructure/billing-export/teardown  - destroy BQ dataset via Terraform (SSE)
"""

from __future__ import annotations

import json
import logging
from contextlib import aclosing

import anyio
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.credentials import get_google_credentials_provider
from app.adapters.credentials.base import CredentialsProvider
from app.api.dependencies import require_permission
from app.api.streaming_responses import ClosingStreamingResponse
from app.api.terraform_streaming import client_event
from app.database import get_session
from app.adapters.credentials.credential_injector import load_gcp_credentials
from app.platform.platform_config_service import PlatformConfigService
from app.services.billing_export_service import BillingExportService
from app.services import infrastructure_operations as ops
from app.services.terraform_executor import TerraformExecutor, TerraformProgressEvent

logger = logging.getLogger("bioaf.billing_export_api")


def get_credentials_provider() -> CredentialsProvider:
    """The Google credentials provider: the billing export is a BigQuery dataset, on any installation cloud. Tests patch this seam."""
    return get_google_credentials_provider()


router = APIRouter(tags=["billing_export"])


async def _deploy_as_operation(session: AsyncSession, current_user: dict) -> dict:
    """Configure and deploy billing export as one accepted infrastructure operation."""
    op_id, _ = await ops.accept(action="billing_export_enable", principal=ops.Principal.from_user(current_user))
    async with ops.owned(op_id):
        result = await deploy_billing_export_module(session, int(current_user["sub"]))
    await ops.finish(
        op_id,
        ops.module_apply_result(
            result, "Billing export dataset created.", "Creating the billing export dataset failed."
        ),
    )
    return result


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class BillingExportStatusResponse(BaseModel):
    configured: bool
    dataset_id: str
    console_url: str
    table_id: str = ""


class BillingExportEnableResponse(BaseModel):
    status: str
    message: str = ""


class BillingExportVerifyResponse(BaseModel):
    configured: bool
    table_id: str = ""
    message: str = ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

BILLING_EXPORT_CONFIG_KEYS = [
    "gcp_project_id",
    "gcp_credentials_configured",
    "gcp_credential_source",
    "gcp_service_account_key",
    "gcp_service_account_email",
    "terraform_initialized",
    "billing_export_configured",
    "billing_export_dataset",
    "billing_export_table",
]


async def _read_billing_config(session: AsyncSession) -> dict:
    from app.platform.platform_config_service import PlatformConfigService

    return await PlatformConfigService.get_many(session, BILLING_EXPORT_CONFIG_KEYS)


async def deploy_billing_export_module(session: AsyncSession, user_id: int) -> dict:
    """Run Terraform plan + apply for the billing_export module.

    On success, stores the dataset ID in platform_config.
    """
    run = await TerraformExecutor.run_plan(session, user_id, module_name="billing_export")
    await session.commit()

    if run.status != "awaiting_confirmation":
        return {"status": "failed", "message": run.error_message or "Plan failed"}

    # Fully consume the generator to avoid closing it mid-iteration, which
    # would trigger GeneratorExit while asyncpg still has an operation in
    # flight (run_apply flushes progress updates internally).
    from app.services.terraform_stream import INTERRUPTED_EVENT, UNFINISHED_APPLY_MESSAGE, read_outcome

    outcome, terminal = await read_outcome(TerraformExecutor.run_apply(session, run.id, user_id))
    if not outcome.succeeded:
        # A failure or an interruption (a cancelled operation) is never reported as completed, and no
        # dataset is recorded. The run the executor recorded is committed: an outcome left uncommitted
        # would read as Terraform having run with no recorded result, which requires recovery.
        await session.commit()
        message = terminal.message if outcome.failed and terminal is not None else UNFINISHED_APPLY_MESSAGE
        # "interrupted" lets the operation record a cancellation as cancelled (not an apply failure);
        # the API response keeps its shape.
        return {"status": "failed", "message": message, "interrupted": outcome.terminal_event == INTERRUPTED_EVENT}

    outputs = (terminal.extra if terminal is not None else {}).get("outputs", {})
    dataset_id = outputs.get("dataset_id", {}).get("value", "billing_export")
    await PlatformConfigService.set(session, "billing_export_dataset", dataset_id)
    await session.commit()
    return {"status": "completed"}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get(
    "/api/v1/infrastructure/billing-export/status",
    response_model=BillingExportStatusResponse,
)
async def billing_export_status(
    current_user: dict = require_permission("cost_center", "view"),
    session: AsyncSession = Depends(get_session),
) -> BillingExportStatusResponse:
    """Check whether BigQuery billing export is configured."""
    config = await _read_billing_config(session)
    project_id = config.get("gcp_project_id", "")
    dataset_id = config.get("billing_export_dataset", "")
    configured = config.get("billing_export_configured", "false") == "true"
    table_id = config.get("billing_export_table", "")

    console_url = f"https://console.cloud.google.com/billing/export?project={project_id}"

    return BillingExportStatusResponse(
        configured=configured,
        dataset_id=dataset_id,
        console_url=console_url,
        table_id=table_id,
    )


@router.post(
    "/api/v1/infrastructure/billing-export/enable",
    response_model=BillingExportEnableResponse,
)
async def billing_export_enable(
    current_user: dict = require_permission("cost_center", "view"),
    session: AsyncSession = Depends(get_session),
) -> BillingExportEnableResponse:
    """Create the BigQuery dataset and IAM bindings via Terraform."""
    config = await _read_billing_config(session)

    if config.get("terraform_initialized", "false") != "true":
        raise HTTPException(
            status_code=400,
            detail="Terraform has not been initialized. Run infrastructure bootstrap first.",
        )

    result = await _deploy_as_operation(session, current_user)
    return BillingExportEnableResponse(**result)


@router.post(
    "/api/v1/infrastructure/billing-export/verify",
    response_model=BillingExportVerifyResponse,
)
async def billing_export_verify(
    current_user: dict = require_permission("cost_center", "view"),
    session: AsyncSession = Depends(get_session),
) -> BillingExportVerifyResponse:
    """Verify that the billing export table exists and data is flowing."""
    config = await _read_billing_config(session)
    dataset_id = config.get("billing_export_dataset", "")
    project_id = config.get("gcp_project_id", "")

    if not dataset_id:
        raise HTTPException(
            status_code=400,
            detail="Billing export dataset has not been created. Run enable first.",
        )

    provider = get_credentials_provider()
    try:
        creds = load_gcp_credentials(config)
    except Exception:
        logger.exception("Failed to load GCP credentials for BQ verification")
        creds = None

    try:
        result = await BillingExportService.verify_dataset(project_id, dataset_id, credentials=creds)
    except Exception as exc:
        if not provider.is_permission_denied(exc):
            raise
        # The dataset exists but the backend SA cannot read it. This is the
        # pre-fix state where the dataViewer grant landed on the project's
        # default compute SA instead of the runtime SA (ADR-028). Re-apply the
        # billing_export module (as the impersonated bootstrap SA, which owns
        # the dataset) to move the grant onto the runtime SA, then retry once.
        logger.warning("BQ verify denied; re-applying billing_export to reconcile dataset IAM")
        heal = await _deploy_as_operation(session, current_user)
        if heal.get("status") != "completed":
            raise HTTPException(
                status_code=500,
                detail=(
                    f"Could not reconcile billing export permissions: {heal.get('message') or 'Terraform apply failed'}"
                ),
            )
        try:
            result = await BillingExportService.verify_dataset(project_id, dataset_id, credentials=creds)
        except Exception as retry_exc:
            if not provider.is_permission_denied(retry_exc):
                raise
            logger.exception("BQ verify still denied after reconciling dataset IAM")
            raise HTTPException(
                status_code=503,
                detail=(
                    "Reconciled billing export permissions, but the dataset is not yet "
                    "readable. IAM changes can take a few seconds to propagate; click "
                    "Verify again shortly."
                ),
            )

    if not result["found"]:
        return BillingExportVerifyResponse(
            configured=False,
            message="Billing export table not found. Data may take up to 24 hours to appear after enabling export.",
        )

    table_id = result["table_id"]

    # Persist configuration
    for key, value in [
        ("billing_export_configured", "true"),
        ("billing_export_table", table_id),
    ]:
        await PlatformConfigService.set(session, key, value)
    await session.commit()

    return BillingExportVerifyResponse(
        configured=True,
        table_id=table_id,
        message="Billing export verified and configured.",
    )


def _sse_event(event: TerraformProgressEvent) -> str:
    """Format a TerraformProgressEvent as an SSE data line."""
    payload = {
        "event_type": event.event_type,
        "message": event.message,
        "resource_address": event.resource_address,
        "resources_completed": event.resources_completed,
        "resources_total": event.resources_total,
        "log_line": event.log_line,
    }
    return f"data: {json.dumps(payload)}\n\n"


@router.post("/api/v1/infrastructure/billing-export/teardown")
async def billing_export_teardown(
    current_user: dict = require_permission("cost_center", "view"),
    session: AsyncSession = Depends(get_session),
) -> ClosingStreamingResponse:
    """Destroy the BigQuery billing export dataset via Terraform.

    Streams SSE progress events. On success, clears billing export
    entries from platform_config so the setup flow can be re-run.
    """
    config = await _read_billing_config(session)

    if config.get("terraform_initialized", "false") != "true":
        raise HTTPException(
            status_code=400,
            detail="Terraform has not been initialized.",
        )

    user_id = int(current_user["sub"])
    # One operation across Terraform destroy and the final configuration cleanup.
    op_id, _ = await ops.accept(action="billing_export_teardown", principal=ops.Principal.from_user(current_user))

    async def teardown_events():
        completed = False
        try:
            async with aclosing(
                TerraformExecutor.run_destroy(session=session, user_id=user_id, module_name="billing_export")
            ) as events:
                async for event in events:
                    if event.event_type == "apply_complete":
                        completed = True
                    yield event
        finally:
            with anyio.CancelScope(shield=True):
                if completed:
                    for key in (
                        "billing_export_configured",
                        "billing_export_dataset",
                        "billing_export_table",
                    ):
                        await PlatformConfigService.set(session, key, None)
                await session.commit()

    gen = ops.operation_stream(op_id, teardown_events(), terminal="terraform")

    async def event_generator():
        try:
            async with aclosing(gen) as events:
                async for event in events:
                    yield _sse_event(client_event(event))
        except Exception as exc:
            logger.error("Billing export apply error: %s", exc, exc_info=True)
            error_event = TerraformProgressEvent(
                event_type="apply_error",
                message="Apply failed unexpectedly",
            )
            yield _sse_event(error_event)

    return ClosingStreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
