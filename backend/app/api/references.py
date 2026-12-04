"""Reference data management API endpoints."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import require_permission
from app.models.reference_dataset import REFERENCE_CATEGORIES, REFERENCE_SCOPES
from app.database import get_session
from app.schemas.reference_dataset import (
    ReferenceFilterOptions,
    ImpactSummary,
    ReferenceDatasetCreate,
    ReferenceDatasetDetailResponse,
    ReferenceDatasetListResponse,
    ReferenceDatasetResponse,
    ReferenceDeprecateRequest,
    ReferenceImportRequest,
    ReferenceImportStartResponse,
    ReferenceImportStatusResponse,
    ReferenceUploadCancelRequest,
    ReferenceUploadCompleteRequest,
    ReferenceUploadInitRequest,
    ReferenceUploadInitResponse,
    ReferenceUploadPartsRequest,
    ReferenceUploadPartsResponse,
    ReferenceUploadSlot,
    ReferenceUploadStatusResponse,
)
from app.services.reference_data_service import ReferenceDataService

router = APIRouter(prefix="/api/references", tags=["references"])


def _response(dataset) -> ReferenceDatasetResponse:
    return ReferenceDatasetResponse.model_validate(dataset)


def _detail_response(dataset) -> ReferenceDatasetDetailResponse:
    from app.schemas.reference_dataset import ReferenceDatasetFileResponse, UserSummary
    from app.services.file_type_utils import detect_reference_file_type

    def _to_file(f) -> ReferenceDatasetFileResponse:
        resp = ReferenceDatasetFileResponse.model_validate(f)
        # Read-side backfill: rows imported before the URL-import flow set
        # file_type, or before the detector covered a given extension,
        # have file_type=None. Derive it from the filename so the Type
        # column shows a useful label without a data migration. (Not
        # persisted; the next write to this row picks up whatever the
        # detector knows then.)
        if not resp.file_type:
            resp.file_type = detect_reference_file_type(f.filename)
        return resp

    files = [_to_file(f) for f in (dataset.files or [])]
    uploaded_by = UserSummary.model_validate(dataset.uploaded_by) if dataset.uploaded_by else None
    approved_by = UserSummary.model_validate(dataset.approved_by) if dataset.approved_by else None

    return ReferenceDatasetDetailResponse(
        **ReferenceDatasetResponse.model_validate(dataset).model_dump(),
        files=files,
        uploaded_by=uploaded_by,
        approved_by=approved_by,
    )


@router.get("", response_model=ReferenceDatasetListResponse)
async def list_references(
    category: str | None = None,
    scope: str | None = None,
    status: str | None = None,
    name_search: str | None = None,
    current_user: dict = require_permission("pipelines", "view"),
    session: AsyncSession = Depends(get_session),
):
    """List reference datasets with optional filters."""
    org_id = int(current_user["org_id"])
    refs, total = await ReferenceDataService.list_references(
        session, org_id, category=category, scope=scope, status=status, name_search=name_search
    )
    return ReferenceDatasetListResponse(
        references=[_response(r) for r in refs],
        total=total,
    )


@router.get("/filter-options", response_model=ReferenceFilterOptions)
async def get_filter_options(
    current_user: dict = require_permission("pipelines", "view"),
):
    """Vocabularies for the Reference Data filter controls.

    Declared before /{reference_id} so FastAPI matches the literal path instead
    of trying to coerce "filter-options" into an id.
    """
    return ReferenceFilterOptions(categories=REFERENCE_CATEGORIES, scopes=REFERENCE_SCOPES)


@router.get("/by-name", response_model=ReferenceDatasetListResponse)
async def list_versions_by_name(
    name: str,
    category: str,
    current_user: dict = require_permission("pipelines", "view"),
    session: AsyncSession = Depends(get_session),
):
    """Return every version for a (name, category) tuple, newest first."""
    org_id = int(current_user["org_id"])
    refs, total = await ReferenceDataService.list_versions_by_name(session, org_id, name=name, category=category)
    return ReferenceDatasetListResponse(
        references=[_response(r) for r in refs],
        total=total,
    )


@router.get("/{reference_id}", response_model=ReferenceDatasetDetailResponse)
async def get_reference(
    reference_id: int,
    current_user: dict = require_permission("pipelines", "view"),
    session: AsyncSession = Depends(get_session),
):
    """Get reference dataset detail with file manifest."""
    org_id = int(current_user["org_id"])
    dataset = await ReferenceDataService.get_reference(session, reference_id, org_id)
    if not dataset:
        raise HTTPException(404, "Reference dataset not found")
    return _detail_response(dataset)


@router.post("/upload-init", response_model=ReferenceUploadInitResponse)
async def init_upload(
    payload: ReferenceUploadInitRequest,
    request: Request,
    current_user: dict = require_permission("references", "upload"),
    session: AsyncSession = Depends(get_session),
):
    """Initiate a resumable upload session for a new reference dataset.

    Returns one GCS resumable session URL per declared file. The browser then
    PUTs chunks against those URLs directly.
    """
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])
    origin = request.headers.get("origin")

    try:
        dataset, uploads = await ReferenceDataService.init_upload(
            session, org_id, user_id, payload, request_origin=origin
        )
        await session.commit()
    except ValueError as e:
        await session.rollback()
        msg = str(e)
        if "already exists" in msg:
            raise HTTPException(409, msg)
        if "not configured" in msg:
            raise HTTPException(503, msg)
        raise HTTPException(400, msg)

    return ReferenceUploadInitResponse(
        reference_id=dataset.id,
        gcs_prefix=dataset.gcs_prefix,
        uploads=[ReferenceUploadSlot(**u) for u in uploads],
    )


@router.get("/{reference_id}/uploads/{upload_token}", response_model=ReferenceUploadStatusResponse)
async def get_upload_status(
    reference_id: int,
    upload_token: str,
    current_user: dict = require_permission("references", "upload"),
    session: AsyncSession = Depends(get_session),
):
    """Where one file of the caller's own reference upload stands."""
    from app.services.reference_uploads import ReferenceUploads

    org_id, user_id = int(current_user["org_id"]), int(current_user["sub"])
    return ReferenceUploadStatusResponse(
        **await ReferenceUploads.status(session, org_id, user_id, reference_id, upload_token)
    )


@router.post("/{reference_id}/uploads/{upload_token}/parts", response_model=ReferenceUploadPartsResponse)
async def sign_upload_parts(
    reference_id: int,
    upload_token: str,
    body: ReferenceUploadPartsRequest,
    current_user: dict = require_permission("references", "upload"),
    session: AsyncSession = Depends(get_session),
):
    """Signed links for parts of one file of the caller's own S3 reference upload."""
    from app.services.reference_uploads import ReferenceUploads

    org_id, user_id = int(current_user["org_id"]), int(current_user["sub"])
    urls = await ReferenceUploads.sign_parts(session, org_id, user_id, reference_id, upload_token, body.part_numbers)
    return ReferenceUploadPartsResponse(urls=urls)


@router.post("/{reference_id}/uploads/{upload_token}/complete", response_model=ReferenceUploadStatusResponse)
async def complete_upload_file(
    reference_id: int,
    upload_token: str,
    body: ReferenceUploadCompleteRequest | None = None,
    current_user: dict = require_permission("references", "upload"),
    session: AsyncSession = Depends(get_session),
):
    """Confirm storage holds exactly the file the page sent and bioAF knows its MD5. 409
    ``upload_not_finished`` while storage is still receiving it; 409 ``upload_verifying`` while bioAF
    reads the stored bytes (keep checking); 422 ``upload_incomplete`` or ``upload_checksum_failed``
    when nothing can be saved. 200 means ``checksum`` is ``verified`` on every provider."""
    from app.adapters.models import UploadedPart
    from app.database import async_session_factory
    from app.services.reference_uploads import ReferenceUploads

    parts = None
    if body is not None and body.parts is not None:
        parts = [UploadedPart(number=p.number, etag=p.etag) for p in body.parts]
    org_id, user_id = int(current_user["org_id"]), int(current_user["sub"])
    await ReferenceUploads.complete(session, org_id, user_id, reference_id, upload_token, parts)
    await session.commit()
    await ReferenceUploads.confirm_checksum(async_session_factory, org_id, user_id, reference_id, upload_token)
    return ReferenceUploadStatusResponse(
        **await ReferenceUploads.status(session, org_id, user_id, reference_id, upload_token)
    )


@router.post("/{reference_id}/uploads/{upload_token}/cancel", response_model=ReferenceUploadStatusResponse)
async def cancel_upload_file(
    reference_id: int,
    upload_token: str,
    body: ReferenceUploadCancelRequest | None = None,
    current_user: dict = require_permission("references", "upload"),
    session: AsyncSession = Depends(get_session),
):
    """Cancel one file of the caller's own unsaved upload; settlement confirms it stopped."""
    import logging

    from app.database import async_session_factory
    from app.services.reference_uploads import ReferenceUploads
    from app.services.upload_settlement import settle

    org_id, user_id = int(current_user["org_id"]), int(current_user["sub"])
    stage = await ReferenceUploads.cancel(
        session,
        org_id,
        user_id,
        reference_id,
        upload_token,
        reason=(body or ReferenceUploadCancelRequest()).reason,
    )
    await session.commit()
    if stage == "cancelling":
        try:
            await settle(async_session_factory, upload_token)
        except Exception as exc:  # the background settlement keeps trying
            logging.getLogger("bioaf.references").warning(
                "Reference upload cancel not confirmed yet (error_type=%s)", type(exc).__name__
            )
    return ReferenceUploadStatusResponse(
        **await ReferenceUploads.status(session, org_id, user_id, reference_id, upload_token)
    )


@router.post("/import", response_model=ReferenceImportStartResponse)
async def start_import(
    payload: ReferenceImportRequest,
    current_user: dict = require_permission("references", "upload"),
    session: AsyncSession = Depends(get_session),
):
    """Launch a per-import GKE Job to download a reference from a public URL."""
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    try:
        dataset, job_id = await ReferenceDataService.start_import(session, org_id, user_id, payload)
        await session.commit()
    except ValueError as e:
        await session.rollback()
        msg = str(e)
        if "already exists" in msg:
            raise HTTPException(409, msg)
        if "not configured" in msg:
            raise HTTPException(503, msg)
        raise HTTPException(400, msg)

    return ReferenceImportStartResponse(reference_id=dataset.id, import_job_id=job_id, status="pending")


@router.get("/{reference_id}/import-status", response_model=ReferenceImportStatusResponse)
async def get_import_status(
    reference_id: int,
    current_user: dict = require_permission("references", "view"),
    session: AsyncSession = Depends(get_session),
):
    """Read the in-flight import progress row."""
    org_id = int(current_user["org_id"])
    return await ReferenceDataService.get_import_status(session, reference_id, org_id)


@router.post("/{reference_id}/import-cancel", status_code=204)
async def cancel_import(
    reference_id: int,
    current_user: dict = require_permission("references", "upload"),
    session: AsyncSession = Depends(get_session),
):
    """Terminate the GKE job and purge the in-flight reference."""
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])
    try:
        await ReferenceDataService.cancel_import(session, reference_id, org_id, user_id)
        await session.commit()
    except ValueError as e:
        await session.rollback()
        raise HTTPException(400, str(e))

    return Response(status_code=204)


@router.post("/{reference_id}/recover-finalize", response_model=ReferenceDatasetDetailResponse)
async def recover_finalize(
    reference_id: int,
    current_user: dict = require_permission("references", "upload"),
    session: AsyncSession = Depends(get_session),
):
    """Recover a reference dataset stuck in 'uploading' whose bytes are
    already in GCS. Lists the blobs under the dataset's gcs_prefix,
    builds an ImportResult from what's actually there, and runs the
    standard finalize_import. Returns 409 if the dataset is not in
    'uploading' (recovery is only meaningful for a stuck row); 400 if
    the prefix is empty (cancel + retry rather than finalize a no-op).
    """
    org_id = int(current_user["org_id"])
    try:
        await ReferenceDataService.recover_finalize(
            session, reference_id=reference_id, org_id=org_id, user_id=int(current_user["sub"])
        )
        await session.commit()
    except ValueError as e:
        await session.rollback()
        msg = str(e)
        if "not found" in msg:
            raise HTTPException(404, msg)
        if "not in 'uploading'" in msg:
            raise HTTPException(409, msg)
        raise HTTPException(400, msg)

    refreshed = await ReferenceDataService.get_reference(session, reference_id, org_id)
    if refreshed is None:
        raise HTTPException(404, "Reference dataset not found after finalize")
    return _detail_response(refreshed)


@router.post("/{reference_id}/upload-complete", response_model=ReferenceDatasetDetailResponse)
async def upload_complete(
    reference_id: int,
    current_user: dict = require_permission("references", "upload"),
    session: AsyncSession = Depends(get_session),
):
    """Finalize a resumable upload: list GCS, verify files, persist md5+size."""
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    try:
        await ReferenceDataService.upload_complete(session, reference_id, org_id, user_id)
        await session.commit()
    except ValueError as e:
        await session.rollback()
        msg = str(e)
        if "not found" in msg.lower():
            raise HTTPException(404, msg)
        if "not configured" in msg.lower():
            raise HTTPException(503, msg)
        raise HTTPException(400, msg)

    dataset = await ReferenceDataService.get_reference(session, reference_id, org_id)
    return _detail_response(dataset)


@router.post("/{reference_id}/abort", status_code=204)
async def abort_upload(
    reference_id: int,
    current_user: dict = require_permission("references", "upload"),
    session: AsyncSession = Depends(get_session),
):
    """Abort an in-flight upload: purge GCS objects and delete the row. Idempotent."""
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    try:
        await ReferenceDataService.abort_upload(session, reference_id, org_id, user_id)
        await session.commit()
    except ValueError as e:
        await session.rollback()
        msg = str(e)
        if "not configured" in msg.lower():
            raise HTTPException(503, msg)
        raise HTTPException(400, msg)

    return Response(status_code=204)


@router.post("", response_model=ReferenceDatasetDetailResponse, status_code=201)
async def create_reference(
    data: ReferenceDatasetCreate,
    current_user: dict = require_permission("pipelines", "create"),
    session: AsyncSession = Depends(get_session),
):
    """Create a new reference dataset with file manifest."""
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    try:
        dataset = await ReferenceDataService.create_reference(session, org_id, user_id, data)
        await session.commit()
    except Exception as e:
        await session.rollback()
        # Check for unique constraint violation
        if "uq_reference_org_name_version" in str(e):
            raise HTTPException(409, f"Reference dataset '{data.name}' version '{data.version}' already exists")
        raise HTTPException(400, str(e))

    # Reload with relationships
    dataset = await ReferenceDataService.get_reference(session, dataset.id, org_id)
    return _detail_response(dataset)


@router.post("/{reference_id}/deprecate", response_model=ReferenceDatasetResponse)
async def deprecate_reference(
    reference_id: int,
    data: ReferenceDeprecateRequest,
    current_user: dict = require_permission("pipelines", "create"),
    session: AsyncSession = Depends(get_session),
):
    """Deprecate a reference dataset. Public scope enters pending_approval."""
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    dataset = await ReferenceDataService.deprecate_reference(session, reference_id, org_id, user_id, data)
    await session.commit()

    return _response(dataset)


@router.post("/{reference_id}/approve-deprecation", response_model=ReferenceDatasetResponse)
async def approve_deprecation(
    reference_id: int,
    current_user: dict = require_permission("infrastructure", "configure"),
    session: AsyncSession = Depends(get_session),
):
    """Admin approves a pending public deprecation."""
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    dataset = await ReferenceDataService.approve_deprecation(session, reference_id, org_id, user_id)
    await session.commit()

    return _response(dataset)


@router.get("/{reference_id}/impact", response_model=ImpactSummary)
async def get_impact(
    reference_id: int,
    current_user: dict = require_permission("pipelines", "view"),
    session: AsyncSession = Depends(get_session),
):
    """Get impact assessment: which pipeline runs and experiments used this reference."""
    org_id = int(current_user["org_id"])

    return await ReferenceDataService.get_impact(session, reference_id, org_id)
