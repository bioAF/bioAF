from datetime import datetime

from typing import Literal

from pydantic import BaseModel, Field, computed_field, model_validator

from app.schemas.experiment import UserSummary
from app.schemas.file import UploadedPartRef, UploadSessionView


class LabDocumentTagResponse(BaseModel):
    id: int
    name: str


class LabDocumentNoteCreate(BaseModel):
    body: str = Field(..., min_length=1, max_length=10000)


class LabDocumentNoteResponse(BaseModel):
    id: int
    body: str
    user: UserSummary | None = None
    created_at: datetime
    deleted: bool = False


class LabDocumentVersionResponse(BaseModel):
    version_number: int
    file_name: str
    file_size_bytes: int | None = None
    md5_checksum: str | None = None
    change_note: str | None = None
    uploaded_by: UserSummary | None = None
    uploaded_at: datetime


class LabDocumentResponse(BaseModel):
    id: int
    title: str
    description: str | None = None
    file_name: str
    current_version: int
    file_size_bytes: int | None = None
    mime_type: str | None = None
    md5_checksum: str | None = None
    is_archived: bool
    tags: list[LabDocumentTagResponse] = []
    created_by: UserSummary | None = None
    created_at: datetime
    updated_at: datetime


class LabDocumentListResponse(BaseModel):
    documents: list[LabDocumentResponse]
    total: int
    page: int
    page_size: int


class LabDocumentUploadUrlRequest(BaseModel):
    file_name: str = Field(..., max_length=500)
    mime_type: str | None = Field(default=None, max_length=255)
    # The size of the file the browser will send. A document holds at least one byte. The stored
    # object must match it before the upload can be filed.
    size_bytes: int | None = Field(default=None, ge=1)
    # 2: the page follows the typed ``upload`` descriptor (GCS resumable or S3 multipart) and sends
    # its size. Absent (1): an older page that can only send to one GCS session URL.
    contract_version: Literal[1, 2] = 1

    @model_validator(mode="after")
    def _size_is_declared(self) -> "LabDocumentUploadUrlRequest":
        if self.contract_version >= 2 and self.size_bytes is None:
            raise ValueError("size_bytes is required")
        return self


class LabDocumentUploadUrlResponse(BaseModel):
    upload_token: str
    # The GCS session URL, kept for older pages. None for an S3 multipart upload: its parts are
    # signed one batch at a time, and its upload handle never leaves the server.
    signed_url: str | None
    gcs_uri: str
    upload: UploadSessionView | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def storage_uri(self) -> str:
        """Neutral alias of gcs_uri (retained legacy mirror); read storage_uri."""
        return self.gcs_uri


class LabDocumentCreate(BaseModel):
    upload_token: str
    title: str = Field(..., max_length=500)
    description: str | None = None
    tag_ids: list[int] = []


class LabDocumentUrlImportRequest(BaseModel):
    # ``str`` (not HttpUrl) so the service can validate the scheme and return a
    # friendly 400; an unparseable URL still fails there.
    url: str = Field(..., min_length=1, max_length=2000)
    title: str | None = Field(default=None, max_length=500)
    description: str | None = None
    tag_ids: list[int] = []


class LabDocumentUrlImportResponse(BaseModel):
    id: int
    status: str
    document_id: int | None = None
    error_message: str | None = None


class LabDocumentVersionCreate(BaseModel):
    upload_token: str
    change_note: str | None = Field(default=None, max_length=500)


class LabDocumentUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=500)
    description: str | None = None
    tag_ids: list[int] | None = None


class LabDocumentTagCreate(BaseModel):
    name: str = Field(..., max_length=100)


class LabDocumentUploadPartsRequest(BaseModel):
    part_numbers: list[int] = Field(min_length=1, max_length=100)


class LabDocumentUploadPartsResponse(BaseModel):
    urls: dict[int, str]


class LabDocumentUploadCompleteRequest(BaseModel):
    # The parts of an S3 multipart upload, as storage acknowledged them (ETag per part). A GCS
    # session sends none: storage already has the object when its last chunk is accepted.
    parts: list[UploadedPartRef] | None = Field(default=None, max_length=10_000)


class LabDocumentUploadCancelRequest(BaseModel):
    # "interrupted" when the browser stops an upload after a failure rather than at the uploader's request.
    reason: Literal["cancelled", "interrupted"] = "cancelled"


class LabDocumentUploadStatusResponse(BaseModel):
    """Where a browser document upload stands. Never includes its storage session."""

    upload_token: str
    reference: str
    # issued (being sent), received (stored, not yet saved as a document), filed, cancelling,
    # cancelled, or failed.
    stage: str
    expected_size: int | None = None
    received_size: int | None = None
    document_id: int | None = None
    document_version: int | None = None
    # verified (the MD5 of exactly the stored bytes is known; it is what the saved document
    # carries), pending (bioAF is reading it), failed (nothing will be saved), or null before the
    # bytes are received. The same on every storage provider.
    checksum: str | None = None
    md5: str | None = None
