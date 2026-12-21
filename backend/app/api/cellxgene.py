from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import require_permission, require_results_view
from app.database import get_session
from app.schemas.cellxgene import CellxgenePublicationResponse, CellxgenePublishableFile, CellxgenePublishRequest
from app.schemas.experiment import UserSummary
from app.schemas.file import FileResponse
from app.services.cellxgene_service import CellxgeneService

router = APIRouter(prefix="/api/cellxgene", tags=["cellxgene"])


def _pub_response(pub) -> CellxgenePublicationResponse:
    file_resp = None
    if pub.file:
        file_resp = FileResponse(
            id=pub.file.id,
            filename=pub.file.filename,
            gcs_uri=pub.file.storage_uri,
            size_bytes=pub.file.size_bytes,
            md5_checksum=pub.file.md5_checksum,
            file_type=pub.file.file_type,
            tags=pub.file.tags_json if isinstance(pub.file.tags_json, list) else [],
            uploader=None,
            upload_timestamp=pub.file.upload_timestamp,
            created_at=pub.file.created_at,
        )
    return CellxgenePublicationResponse(
        id=pub.id,
        dataset_name=pub.dataset_name,
        stable_url=pub.stable_url,
        access_url=pub.access_url,
        status=pub.status,
        file=file_resp,
        experiment_id=pub.experiment_id,
        published_by=UserSummary(id=pub.published_by.id, name=pub.published_by.name, email=pub.published_by.email)
        if pub.published_by
        else None,
        published_at=pub.published_at,
        created_at=pub.created_at,
    )


@router.post("/publish", response_model=CellxgenePublicationResponse)
async def publish_dataset(
    body: CellxgenePublishRequest,
    current_user: dict = require_permission("experiments", "create"),
    session: AsyncSession = Depends(get_session),
):
    from app.adapters.registry import require_capability

    require_capability("cellxgene")
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    # Check component enabled
    from app.services.component_service import ComponentService

    if not await ComponentService.is_enabled(session, "cellxgene"):
        raise HTTPException(400, "cellxgene component is not enabled")

    pub = await CellxgeneService.publish_dataset(
        session,
        org_id,
        user_id,
        file_id=body.file_id,
        experiment_id=body.experiment_id,
        dataset_name=body.dataset_name,
    )
    pub_id = pub.id
    await session.commit()
    pub = await CellxgeneService.get_publication(session, org_id, pub_id)
    if pub is None:
        # Deleted with its File while it was being published; its viewer record is kept for operators.
        raise HTTPException(404, "Publication not found")
    return _pub_response(pub)


@router.delete("/{publication_id}")
async def unpublish_dataset(
    publication_id: int,
    current_user: dict = require_permission("experiments", "delete"),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])
    user_id = int(current_user["sub"])

    pub = await CellxgeneService.unpublish_dataset(session, org_id, publication_id, user_id)
    if not pub:
        raise HTTPException(404, "Publication not found")
    await session.commit()
    return {"status": "unpublished"}


@router.get("")
async def list_publications(
    current_user: dict = require_results_view(),
    experiment_id: int | None = None,
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])

    pubs = await CellxgeneService.list_publications(session, org_id, experiment_id)
    return [_pub_response(p) for p in pubs]


@router.get("/publishable-files", response_model=list[CellxgenePublishableFile])
async def list_publishable_files(
    current_user: dict = require_results_view(),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])

    files = await CellxgeneService.list_publishable_files(session, org_id)
    return [
        CellxgenePublishableFile(
            id=f.id,
            filename=f.filename,
            gcs_uri=f.storage_uri,
            size_bytes=f.size_bytes,
            file_type=f.file_type,
            project_name=f.project.name if f.project else None,
            experiment_name=f.experiment.name if f.experiment else None,
            sample_names=getattr(f, "_sample_names", []),
            source_type=f.source_type,
            cellxgene_ready=False,
            cellxgene_status="not inspected",
            created_at=f.created_at,
        )
        for f in files
    ]


@router.get("/inspect/{file_id}")
async def inspect_file(
    file_id: int,
    current_user: dict = require_results_view(),
    session: AsyncSession = Depends(get_session),
):
    """Inspect an h5ad file for cellxgene compatibility.

    Downloads and reads HDF5 metadata to check for embeddings.
    """
    from sqlalchemy import select as sa_select

    from app.models.file import File
    from app.services.h5ad_inspector import inspect_h5ad

    org_id = int(current_user["org_id"])

    result = await session.execute(
        sa_select(File).where(
            File.id == file_id,
            File.organization_id == org_id,
            File.deleted_at.is_(None),
            File.storage_deleted.is_(False),
        )
    )
    file = result.scalar_one_or_none()
    if not file:
        raise HTTPException(404, "File not found")

    info = await inspect_h5ad(file.storage_uri)
    return info


@router.get("/{publication_id}", response_model=CellxgenePublicationResponse)
async def get_publication(
    publication_id: int,
    current_user: dict = require_results_view(),
    session: AsyncSession = Depends(get_session),
):
    org_id = int(current_user["org_id"])

    pub = await CellxgeneService.get_publication(session, org_id, publication_id)
    if not pub:
        raise HTTPException(404, "Publication not found")
    return _pub_response(pub)
