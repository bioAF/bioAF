from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, computed_field, field_validator

from app.models.reference_dataset import REFERENCE_CATEGORIES, REFERENCE_SCOPES
from app.schemas.file import UploadedPartRef, UploadSessionView
from app.schemas.user_summary import UserSummary


# --- Request schemas ---


class ReferenceDatasetFileCreate(BaseModel):
    filename: str
    gcs_uri: str
    size_bytes: int | None = None
    md5_checksum: str | None = None
    file_type: str | None = None


class ReferenceDatasetCreate(BaseModel):
    name: str
    category: str
    scope: str
    version: str
    source_url: str | None = None
    gcs_prefix: str
    total_size_bytes: int | None = None
    md5_manifest_json: dict | None = None
    files: list[ReferenceDatasetFileCreate] = []

    @field_validator("category")
    @classmethod
    def validate_category(cls, v: str) -> str:
        if v not in REFERENCE_CATEGORIES:
            raise ValueError(f"category must be one of: {', '.join(REFERENCE_CATEGORIES)}")
        return v

    @field_validator("scope")
    @classmethod
    def validate_scope(cls, v: str) -> str:
        if v not in REFERENCE_SCOPES:
            raise ValueError(f"scope must be one of: {', '.join(REFERENCE_SCOPES)}")
        return v


class ReferenceDeprecateRequest(BaseModel):
    deprecation_note: str
    superseded_by_id: int | None = None


# --- Upload (resumable session) schemas ---


class ReferenceUploadFileSpec(BaseModel):
    filename: str
    size_bytes: int
    content_type: str | None = None
    md5_checksum: str | None = None  # advanced path: client-supplied md5 for verify


class ReferenceUploadInitRequest(BaseModel):
    name: str
    category: str
    scope: str
    version: str
    source_url: str | None = None
    description: str | None = None
    files: list[ReferenceUploadFileSpec]
    # 2: the page follows each file's typed provider descriptor (GCS session or S3 parts) and
    # confirms each file. Absent: an older page that can only PUT to a GCS session URL.
    contract_version: int = 1

    @field_validator("category")
    @classmethod
    def validate_category(cls, v: str) -> str:
        if v not in REFERENCE_CATEGORIES:
            raise ValueError(f"category must be one of: {', '.join(REFERENCE_CATEGORIES)}")
        return v

    @field_validator("scope")
    @classmethod
    def validate_scope(cls, v: str) -> str:
        if v not in REFERENCE_SCOPES:
            raise ValueError(f"scope must be one of: {', '.join(REFERENCE_SCOPES)}")
        return v


class ReferenceUploadSlot(BaseModel):
    filename: str
    # The GCS session URL, kept for older pages. None for an S3 multipart upload: its parts are
    # signed one batch at a time and its upload handle never leaves the server.
    session_url: str | None = None
    expires_at: datetime
    upload_token: str | None = None
    upload: UploadSessionView | None = None


class ReferenceUploadPartsRequest(BaseModel):
    part_numbers: list[int] = Field(min_length=1, max_length=100)


class ReferenceUploadPartsResponse(BaseModel):
    urls: dict[int, str]


class ReferenceUploadCompleteRequest(BaseModel):
    # The parts of an S3 multipart upload, as storage acknowledged them. A GCS session sends none.
    parts: list[UploadedPartRef] | None = Field(default=None, max_length=10_000)


class ReferenceUploadCancelRequest(BaseModel):
    reason: Literal["cancelled", "interrupted"] = "cancelled"


class ReferenceUploadStatusResponse(BaseModel):
    """Where one file of a browser reference upload stands. Never includes its storage session."""

    upload_token: str
    reference: str
    filename: str
    # issued (being sent), received (stored, not yet part of an active dataset), filed, cancelling,
    # cancelled, or failed.
    stage: str
    expected_size: int | None = None
    received_size: int | None = None
    # verified (MD5 of exactly the stored bytes known), pending (being read), failed, or None.
    checksum: str | None = None
    md5: str | None = None


class ReferenceUploadInitResponse(BaseModel):
    reference_id: int
    gcs_prefix: str
    uploads: list[ReferenceUploadSlot]


# --- Import-from-URL (GKE Job) schemas: spec §3 ---


VALID_EXTRACT_MODES = ["none", "gzip", "tar", "tar.gz"]


class ReferenceImportRequest(BaseModel):
    name: str
    category: str
    scope: str
    version: str
    source_url: str
    source_md5_url: str | None = None
    auth_header: str | None = None
    extract: str = "none"
    expected_files: list[str] | None = None
    description: str | None = None

    @field_validator("category")
    @classmethod
    def validate_category(cls, v: str) -> str:
        if v not in REFERENCE_CATEGORIES:
            raise ValueError(f"category must be one of: {', '.join(REFERENCE_CATEGORIES)}")
        return v

    @field_validator("scope")
    @classmethod
    def validate_scope(cls, v: str) -> str:
        if v not in REFERENCE_SCOPES:
            raise ValueError(f"scope must be one of: {', '.join(REFERENCE_SCOPES)}")
        return v

    @field_validator("extract")
    @classmethod
    def validate_extract(cls, v: str) -> str:
        if v not in VALID_EXTRACT_MODES:
            raise ValueError(f"extract must be one of: {', '.join(VALID_EXTRACT_MODES)}")
        return v


class ReferenceImportStartResponse(BaseModel):
    reference_id: int
    import_job_id: str
    status: str


class ReferenceImportStatusResponse(BaseModel):
    reference_id: int
    status: str
    progress_pct: int | None = None
    bytes_downloaded: int | None = None
    total_bytes: int | None = None
    error_message: str | None = None
    import_job_id: str | None = None
    updated_at: datetime | None = None

    model_config = {"from_attributes": True}


class ReferenceImportProgressUpdate(BaseModel):
    """Internal callback body: written by the importer container."""

    status: str
    progress_pct: int | None = None
    bytes_downloaded: int | None = None
    total_bytes: int | None = None
    error_message: str | None = None


# --- Response schemas ---


class ReferenceDatasetFileResponse(BaseModel):
    id: int
    filename: str
    gcs_uri: str
    size_bytes: int | None
    md5_checksum: str | None
    file_type: str | None
    created_at: datetime

    model_config = {"from_attributes": True}

    @computed_field  # type: ignore[prop-decorator]
    @property
    def storage_uri(self) -> str:
        """Neutral alias of gcs_uri (retained legacy mirror); read storage_uri."""
        return self.gcs_uri


class ReferenceDatasetResponse(BaseModel):
    id: int
    organization_id: int
    name: str
    category: str
    scope: str
    version: str
    source_url: str | None
    gcs_prefix: str
    total_size_bytes: int | None
    file_count: int | None
    status: str
    deprecation_note: str | None
    superseded_by_id: int | None
    created_at: datetime

    model_config = {"from_attributes": True}


class ReferenceDatasetDetailResponse(ReferenceDatasetResponse):
    files: list[ReferenceDatasetFileResponse] = []
    uploaded_by: UserSummary | None = None
    approved_by: UserSummary | None = None


class ReferenceDatasetListResponse(BaseModel):
    references: list[ReferenceDatasetResponse]
    total: int


class ReferenceFilterOptions(BaseModel):
    """The vocabularies the Reference Data filters may offer.

    Served rather than hard-coded in the frontend: the page previously kept its
    own copies and they never matched the model (it offered scopes
    "global"/"organization" against REFERENCE_SCOPES of ["public", "internal"],
    so every scope filter returned zero rows).
    """

    categories: list[str]
    scopes: list[str]


# --- Impact schemas ---


class ImpactPipelineRun(BaseModel):
    pipeline_run_id: int
    pipeline_name: str
    pipeline_version: str | None
    experiment_id: int | None
    experiment_name: str | None
    status: str
    review_verdict: str | None = None
    completed_at: datetime | None


class ImpactSummary(BaseModel):
    reference_dataset_id: int
    total_pipeline_runs: int
    total_experiments: int
    pipeline_runs: list[ImpactPipelineRun]
