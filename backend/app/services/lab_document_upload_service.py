"""GCS mechanics for Lab Document uploads (ADR-061).

Direct-to-GCS upload via a resumable upload session (created with the request
Origin so the browser's cross-origin PUT is accepted, mirroring the references
upload flow), then the server reads GCS's own md5Hash/size on finalize and moves
the object into the versioned path
``lab-knowledge/documents/{document_id}/v{n}/{file_name}``. A second entry point
(``create_url_import`` + the ``run_url_import`` background executor) lets the
server pull the bytes from a public URL instead, reading the URL back from a
persisted job so the user-supplied URL is not fetched in the request handler.
Kept separate from LabDocumentService so the DB logic stays testable and the GCS
calls here are the patch points in tests (mirroring GcsStorageService elsewhere).
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
import uuid
from datetime import UTC, datetime, timedelta
from typing import NoReturn
from urllib.parse import unquote, urljoin, urlparse

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.models import UploadedPart, UploadSessionGrant
from app.exceptions import ConflictError, DomainError, NotFoundError, StateError, ValidationError
from app.models.upload_checkpoint import UploadCheckpoint
from app.services.outbound_destination import is_public_address
from app.platform.platform_config_service import PlatformConfigService

from app.services.storage_write_admission import admits_writes  # noqa: E402

logger = logging.getLogger("bioaf.lab_document_upload")

PREFIX = "lab-knowledge/documents"

# Cap server-side URL imports so a hostile or mistaken URL can't exhaust memory
# or disk. Lab documents are small (manuals, policies, PDFs), so 100 MiB is ample.
MAX_URL_DOWNLOAD_BYTES = 100 * 1024 * 1024
URL_FETCH_TIMEOUT_SECONDS = 30.0
# Bound the manual redirect chain (each hop is re-validated against the SSRF guard).
MAX_URL_REDIRECTS = 5


def _resolve_host(host: str, port: int) -> list:
    """The guard's resolver. Replaced by a controlled resolver in tests."""
    return socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)


def _open_http_client():
    """The downloader's HTTP client. Redirects are off so each hop can be checked
    by hand. Replaced by a controlled transport in tests."""
    import httpx

    return httpx.AsyncClient(follow_redirects=False, timeout=URL_FETCH_TIMEOUT_SECONDS)


_NON_PUBLIC = "URL host is not allowed (resolves to a non-public address)"
_MALFORMED = "URL is malformed"


# The shared predicate (app/services/outbound_destination.py), kept under its historical name.
_is_public_address = is_public_address


def _assert_public_url(url: str) -> None:
    """SSRF guard for server-side URL fetches.

    Accepts only an http(s) URL with a host whose address is public under
    ``_is_public_address``; everything else, including link-local (the cloud
    instance metadata endpoint 169.254.169.254) and unique-local (fd00:ec2::254),
    raises ValidationError. Called for the initial URL and again for every
    redirect target so an external host cannot bounce the fetch onto an internal
    address.

    An IP literal is judged as written and never resolved. A resolver can answer
    a literal with a different address: one answered ``2607:7700:0:50::a00:5``
    for ``10.0.0.5``, the guard checked only that public-looking answer, and the
    fetch went ahead. Why the resolver did that is unproven.

    A hostname must resolve, and every answer must pass. **This guard is an
    allowlist, not a denylist**: it must prove every address is public before it
    returns. An empty answer or a failed resolver proves nothing, so it refuses.

    Known limits: httpx resolves the hostname again when it connects, so the
    address checked here need not be the one fetched (a resolution/fetch
    consistency gap, including DNS rebinding). A network-specific IPv6
    translation prefix can make a public-looking answer reach a private IPv4 host;
    only the well-known forms are refused.
    """
    try:
        # urlparse raises for a malformed IPv6 bracket and .port for a nonnumeric
        # or out-of-range port. Both are refusals, not server errors.
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValidationError(_MALFORMED)
    if parsed.scheme not in ("http", "https"):
        raise ValidationError("URL must start with http:// or https://")
    if not host:
        raise ValidationError("URL has no host")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _is_public_address(literal):
            raise ValidationError(_NON_PUBLIC)
        return
    port = port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = _resolve_host(host, port)
    except (OSError, UnicodeError):
        # gaierror subclasses OSError, so this one clause covers a name that does
        # not resolve, a resolver that failed transiently, and descriptor
        # exhaustion alike. UnicodeError is what getaddrinfo raises for an
        # over-long IDNA label. The last two used to escape as 500s, which is a
        # server error standing in for a refusal already decided on.
        raise ValidationError("Could not resolve URL host")
    if not infos:
        # An empty result is the resolver saying it learned nothing. The loop
        # below refuses a bad address, so nothing to loop over meant nothing to
        # refuse, and the fetch went ahead against an address never checked.
        raise ValidationError("Could not resolve URL host")
    for info in infos:
        if not _is_public_address(ipaddress.ip_address(info[4][0])):
            raise ValidationError(_NON_PUBLIC)


# The browser upload contract this server speaks. Version 2 clients send the declared size and
# follow the typed provider descriptor (a GCS resumable session or S3 multipart parts). A request
# without a version is an older page that can only PUT to one GCS session URL.
DOCUMENT_UPLOAD_CONTRACT = 2

# A document is saved only with the MD5 of exactly the stored bytes. When storage reports none (an S3
# multipart object, a GCS object without md5Hash), bioAF reads the received version: inline at
# completion up to this size, otherwise in the lab-document-digests job while the page keeps checking.
INLINE_DIGEST_MAX_BYTES = 64 * 1024 * 1024
# A read that fails is retried with growing waits; after this many attempts the upload ends unsaved.
MAX_DIGEST_ATTEMPTS = 5
# A reader owns an upload's MD5 read for this long, extended while the read makes progress. Another
# reader may take over only once it lapses (a crashed process), and a stale reader's outcome is ignored.
DIGEST_LEASE = timedelta(minutes=10)


def _digest_retry_delay(attempts: int) -> timedelta:
    return timedelta(minutes=min(2**attempts, 30))


_UNKNOWN_UPLOAD = "Upload not found"


class ClientUpgradeRequired(DomainError):
    """An out-of-date page asked for an upload this storage cannot take from it."""

    status_code = 409
    code = "client_upgrade_required"


class UploadIncomplete(DomainError):
    """Storage holds a different number of bytes than the browser declared: nothing is filed."""

    status_code = 422
    code = "upload_incomplete"


class ChecksumPending(DomainError):
    """bioAF is still reading the stored document's MD5: nothing is saved yet. Try again shortly."""

    status_code = 409
    code = "upload_verifying"


class ChecksumFailed(DomainError):
    """The stored bytes could not be confirmed as the upload received: nothing is saved."""

    status_code = 422
    code = "upload_checksum_failed"


class UploadAlreadyFiled(Exception):
    """This upload is already the named document version: filing it again returns that result."""

    def __init__(self, document_id: int, version: int) -> None:
        super().__init__(f"already filed as document {document_id} v{version}")
        self.document_id = document_id
        self.version = version


def _filename_from_response(parsed_url, content_disposition: str | None) -> str:
    """Best-effort file name for a URL import: prefer Content-Disposition's
    filename, else the URL path basename, else a generic default."""
    if content_disposition:
        for part in content_disposition.split(";"):
            part = part.strip()
            if part.lower().startswith("filename="):
                value = part[len("filename=") :].strip().strip('"')
                if value:
                    return os.path.basename(unquote(value))
    base = os.path.basename(unquote(parsed_url.path or "")).strip()
    return base or "document"


class LabDocumentUploadService:
    @staticmethod
    async def _get_working_bucket(session: AsyncSession) -> str:
        name = await PlatformConfigService.get(session, "working_bucket_name")
        if not name or name == "null":
            raise ValidationError("Working bucket not configured. Deploy storage infrastructure first.")
        return name

    @staticmethod
    async def _begin_session(
        adapter, uri: str, *, content_type: str, size_bytes: int | None, origin: str | None
    ) -> UploadSessionGrant:
        """Open the provider session the browser sends the document to (GCS resumable or S3 multipart).

        ``origin`` is forwarded so a GCS session accepts the browser's cross-origin requests, as it
        does for data file uploads. Patch point in tests."""
        return await adapter.begin_upload_session(uri, content_type=content_type, size_bytes=size_bytes, origin=origin)

    @staticmethod
    @admits_writes
    async def initiate(
        session: AsyncSession,
        org_id: int,
        *,
        file_name: str,
        mime_type: str | None = None,
        size_bytes: int | None = None,
        origin: str | None = None,
        user_id: int | None = None,
        contract_version: int = 1,
    ) -> dict:
        """Start a browser upload: record it, then open a provider session for it.

        The checkpoint is written before the session exists, so the upload counts as a storage
        writer from the moment bytes may arrive and everything needed to finish it survives a
        restart. An out-of-date page (no ``contract_version``) can only send one GCS session; on S3
        it is refused and its multipart upload is aborted, never handed out."""
        from app.adapters.registry import get_storage_adapter
        from app.services.file_organization import validate_object_filename
        from app.services.storage_write_admission import require_store_usable
        from app.services.upload_service import _new_checkpoint, _update_checkpoint
        from app.services.upload_settlement import first_check

        file_name = validate_object_filename(file_name)
        if size_bytes is not None and size_bytes < 1:
            raise ValidationError("A document must contain at least one byte.")
        if contract_version >= DOCUMENT_UPLOAD_CONTRACT and size_bytes is None:
            raise ValidationError("The document's size is required.")
        token = str(uuid.uuid4())
        bucket = await LabDocumentUploadService._get_working_bucket(session)
        await require_store_usable(session, "working")
        adapter = get_storage_adapter()
        uri = adapter.build_uri(bucket, f"{PREFIX}/uploads/{token}/{file_name}")
        await _new_checkpoint(
            id=token,
            organization_id=org_id,
            user_id=user_id,
            purpose="lab_document",
            kind="session",
            stage="issued",
            filename=file_name,
            source_uri=uri,
            expected_size=size_bytes,
            mime_type=mime_type,
            progress_at=datetime.now(UTC),
        )
        try:
            grant = await LabDocumentUploadService._begin_session(
                adapter,
                uri,
                content_type=mime_type or "application/octet-stream",
                size_bytes=size_bytes,
                origin=origin,
            )
        except Exception:
            # No session exists, so nothing can arrive: the upload settles as not sent.
            await _update_checkpoint(token, stage="failed", last_error_category="signing_failed")
            raise
        if contract_version < DOCUMENT_UPLOAD_CONTRACT and grant.protocol != "gcs_resumable":
            await LabDocumentUploadService._withdraw(token, grant)
            raise ClientUpgradeRequired(
                "This page is out of date and cannot upload documents to this storage. "
                "Reload bioAF, then upload the document again."
            )
        await _update_checkpoint(
            token, session_protocol=grant.protocol, session_handle=grant.handle, next_reconcile_at=first_check()
        )
        return {
            "upload_token": token,
            # Kept for pages that predate the typed descriptor: a GCS session URL, never an S3 handle.
            "signed_url": grant.url,
            "gcs_uri": uri,
            "storage_uri": uri,
            "upload": {"protocol": grant.protocol, "url": grant.url, "part_size": grant.part_size},
        }

    @staticmethod
    async def _withdraw(token: str, grant: UploadSessionGrant) -> None:
        """Cancel a session nobody was given; settlement keeps trying if the provider does not confirm."""
        from app.services.upload_service import _session_factory, _update_checkpoint
        from app.services.upload_settlement import settle

        now = datetime.now(UTC)
        await _update_checkpoint(
            token,
            session_protocol=grant.protocol,
            session_handle=grant.handle,
            stage="cancelling",
            last_error_category="cancelled",
            cancel_requested_at=now,
            next_reconcile_at=now,
        )
        try:
            await settle(_session_factory(), token)
        except Exception as exc:  # the background settlement keeps trying
            logger.warning("Withdrawn document upload not confirmed yet (error_type=%s)", type(exc).__name__)

    # --- Browser transfer lifecycle (document routes) -------------------------

    @staticmethod
    async def _load(session: AsyncSession, org_id: int, token: str, user_id: int | None = None) -> UploadCheckpoint:
        """This Organization's document upload, and (when given) only the uploader's own.

        Another purpose (a data file or reference upload), another Organization, or another user's
        upload is answered exactly like an unknown token."""
        checkpoint = await session.get(UploadCheckpoint, token, populate_existing=True)
        if (
            checkpoint is None
            or checkpoint.purpose != "lab_document"
            or checkpoint.organization_id != org_id
            or (user_id is not None and checkpoint.user_id != user_id)
        ):
            raise NotFoundError(_UNKNOWN_UPLOAD)
        return checkpoint

    @staticmethod
    async def sign_parts(
        session: AsyncSession, org_id: int, user_id: int, token: str, part_numbers: list[int]
    ) -> dict[int, str]:
        """Signed links for parts of the uploader's own S3 document upload that is still being sent."""
        from app.adapters.registry import get_storage_adapter

        checkpoint = await LabDocumentUploadService._load(session, org_id, token, user_id)
        if checkpoint.kind != "session" or checkpoint.stage != "issued":
            raise StateError("Only an upload that is still being sent can get part links.")
        if checkpoint.session_protocol != "s3_multipart" or not checkpoint.session_handle:
            raise StateError("This upload is not sent in parts.")
        numbers = sorted(set(part_numbers))
        if not numbers or numbers[0] < 1 or numbers[-1] > 10_000:
            raise ValidationError("Part numbers must be between 1 and 10000.")
        return await get_storage_adapter().sign_upload_parts(checkpoint.source_uri, checkpoint.session_handle, numbers)

    @staticmethod
    async def complete(
        session: AsyncSession, org_id: int, user_id: int, token: str, parts: list[UploadedPart] | None
    ) -> UploadCheckpoint:
        """The browser says it sent everything: confirm the provider has the whole object.

        Received only when storage holds exactly the declared number of bytes. A repeated
        completion of a received or filed upload changes nothing."""
        from app.services.upload_service import lock_upload

        await lock_upload(session, token)
        checkpoint = await LabDocumentUploadService._load(session, org_id, token, user_id)
        LabDocumentUploadService._refuse_ended(checkpoint)
        if checkpoint.stage == "issued":
            await LabDocumentUploadService._ensure_received(session, checkpoint, parts)
        return await LabDocumentUploadService._load(session, org_id, token)

    @staticmethod
    def _refuse_ended(checkpoint: UploadCheckpoint) -> None:
        if checkpoint.stage not in ("cancelling", "cancelled", "failed"):
            return
        if checkpoint.last_error_category == "checksum_failed":
            raise ChecksumFailed(
                "bioAF could not confirm the stored document is the file that was sent. Nothing was "
                f"saved. Upload the document again. Reference {checkpoint.reference}."
            )
        raise StateError("This upload was cancelled or did not finish. Upload the document again.")

    @staticmethod
    async def _refuse_changed(session: AsyncSession, checkpoint: UploadCheckpoint) -> NoReturn:
        """The stored bytes are no longer the version whose MD5 was established: end the upload
        unsaved (settlement removes what it owns) and refuse, the same on every provider."""
        from app.services.upload_service import _session_factory

        logger.warning("Document upload %s changed in storage after it was received; not saved", checkpoint.reference)
        await LabDocumentUploadService._fail_checksum(_session_factory(), checkpoint.id)
        await session.refresh(checkpoint)
        LabDocumentUploadService._refuse_ended(checkpoint)
        raise ChecksumFailed(
            "bioAF could not confirm the stored document is the file that was sent. Nothing was "
            f"saved. Upload the document again. Reference {checkpoint.reference}."
        )

    @staticmethod
    def trusted_md5(checkpoint: UploadCheckpoint) -> str | None:
        """The MD5 of exactly the received bytes: storage's own trustworthy report, or bioAF's read."""
        return checkpoint.source_native_md5 or checkpoint.source_streamed_md5

    @staticmethod
    def checksum_state(checkpoint: UploadCheckpoint) -> str | None:
        # A failure outranks an MD5 recorded earlier: those bytes are not what would be saved.
        if checkpoint.last_error_category == "checksum_failed":
            return "failed"
        if LabDocumentUploadService.trusted_md5(checkpoint):
            return "verified"
        if checkpoint.stage == "received":
            return "pending"
        return None

    @staticmethod
    async def confirm_checksum(session_factory, org_id: int, user_id: int, token: str) -> None:
        """After completion: return once the received upload's MD5 is known, the same way on every
        provider. A small object storage gave no MD5 for is read now; a larger one is read by the
        background job and this answers ``upload_verifying`` until it has. Holds no lock while
        reading."""
        from app.adapters.registry import get_storage_adapter

        async with session_factory() as session:
            checkpoint = await LabDocumentUploadService._load(session, org_id, token, user_id)
            # The background job's scheduling rule: only a read that is due. A page polling after a
            # failed read waits out its backoff instead of spending the retry budget.
            due = checkpoint.digest_due_at is not None and checkpoint.digest_due_at <= datetime.now(UTC)
            needs_read = (
                checkpoint.stage == "received"
                and due
                and not LabDocumentUploadService.trusted_md5(checkpoint)
                and (checkpoint.source_observed_size or 0) <= INLINE_DIGEST_MAX_BYTES
            )
        if needs_read:
            # Claims the read first: if the background job holds it, this only reports progress.
            await LabDocumentUploadService._record_digest(session_factory, get_storage_adapter(), token)
        async with session_factory() as session:
            checkpoint = await LabDocumentUploadService._load(session, org_id, token, user_id)
            LabDocumentUploadService._refuse_ended(checkpoint)
            if checkpoint.stage == "received" and not LabDocumentUploadService.trusted_md5(checkpoint):
                raise ChecksumPending(
                    "bioAF is checking the stored document. Nothing is saved yet; try again in a moment."
                )

    @staticmethod
    async def _ensure_received(
        session: AsyncSession, checkpoint: UploadCheckpoint, parts: list[UploadedPart] | None
    ) -> None:
        """Move an issued upload to received once the provider confirms the whole object.

        An S3 upload is assembled once (a lost reply is resolved from the provider's state, never by
        assembling again); a GCS session finishes itself. A stored object whose size differs from
        the declaration is refused and removed by settlement: it is never filed."""
        from app.adapters.models import UploadSessionState
        from app.adapters.registry import get_storage_adapter
        from app.services.upload_service import UploadNotFinished, UploadService, _update_checkpoint

        if checkpoint.kind != "session" or not checkpoint.session_handle:
            raise StateError("This upload cannot be confirmed with storage. Upload the document again.")
        adapter = get_storage_adapter()
        uri, handle = checkpoint.source_uri, checkpoint.session_handle
        if checkpoint.session_protocol == "s3_multipart":
            status = await UploadService._assemble_once(adapter, checkpoint.id, checkpoint, parts)
        else:
            status = await adapter.inspect_upload_session(uri, handle)
        if status.state is UploadSessionState.ENDED:
            raise StateError("This upload expired before it finished. Upload the document again.")
        if status.state is not UploadSessionState.COMPLETED:
            raise UploadNotFinished("The upload has not finished sending. Try again in a moment.")
        identity = await adapter.object_identity(uri)
        if checkpoint.expected_size is not None and identity.size_bytes != checkpoint.expected_size:
            now = datetime.now(UTC)
            # The stored bytes are this upload's own: settlement removes them. Nothing is filed.
            await _update_checkpoint(
                checkpoint.id,
                stage="cancelling",
                cancel_from_stage="received",
                last_error_category="size_mismatch",
                cancel_requested_at=now,
                received_size=identity.size_bytes,
                next_reconcile_at=now,
            )
            logger.warning(
                "Document upload %s: storage holds a different size than declared; not filed", checkpoint.reference
            )
            raise UploadIncomplete(
                "The upload did not finish: storage holds a different amount of data than the file that "
                f"was sent. Nothing was saved. Upload the document again. Reference {checkpoint.reference}."
            )
        await _update_checkpoint(
            checkpoint.id,
            stage="received",
            received_size=identity.size_bytes,
            source_observed_size=identity.size_bytes,
            source_version=identity.version,
            source_native_md5=identity.native_md5,
            # No trustworthy MD5 from storage: bioAF reads the received version before it is saved.
            digest_due_at=None if identity.native_md5 else datetime.now(UTC),
            next_reconcile_at=None,
        )

    @staticmethod
    async def status(session: AsyncSession, org_id: int, user_id: int, token: str) -> dict:
        """Where the uploader's own upload stands, without its provider session."""
        checkpoint = await LabDocumentUploadService._load(session, org_id, token, user_id)
        state = LabDocumentUploadService.checksum_state(checkpoint)
        return {
            "upload_token": checkpoint.id,
            "reference": checkpoint.reference,
            "stage": checkpoint.stage,
            "expected_size": checkpoint.expected_size,
            "received_size": checkpoint.received_size,
            "document_id": checkpoint.document_id,
            "document_version": checkpoint.document_version,
            "checksum": state,
            "md5": LabDocumentUploadService.trusted_md5(checkpoint) if state == "verified" else None,
        }

    @staticmethod
    async def cancel(session: AsyncSession, org_id: int, user_id: int, token: str, *, reason: str) -> str:
        """Cancel the uploader's own unfiled upload through the shared settlement lifecycle."""
        from app.services.upload_service import UploadService

        await LabDocumentUploadService._load(session, org_id, token, user_id)
        return await UploadService.cancel_upload(session, org_id, token, user_id, reason=reason)

    # --- URL import (server-side fetch) --------------------------------------

    @staticmethod
    async def _fetch_url(url: str) -> tuple[bytes, str, str | None]:
        """Download a document from a public http(s) URL.

        Returns ``(content, file_name, mime_type)``. Raises ValidationError for a
        non-http(s) scheme, a host that resolves to a non-public address (SSRF
        guard), a too-large body, or any transport/HTTP error. Redirects are
        followed manually so every hop is re-validated. The file name is derived
        from the URL path (or Content-Disposition). Kept as a patch point so tests
        need no network.
        """
        import httpx

        current = url
        try:
            # Redirects are disabled at the client; we follow them by hand so each
            # target passes the SSRF guard before we connect to it.
            async with _open_http_client() as http:
                for _ in range(MAX_URL_REDIRECTS + 1):
                    _assert_public_url(current)
                    async with http.stream("GET", current) as response:
                        if response.is_redirect:
                            location = response.headers.get("location")
                            if not location:
                                raise ValidationError("Redirect without a location")
                            try:
                                current = urljoin(current, location)
                            except ValueError:
                                raise ValidationError(_MALFORMED)
                            continue
                        response.raise_for_status()
                        declared = response.headers.get("content-length")
                        if declared is not None:
                            try:
                                declared_bytes = int(declared)
                            except ValueError:
                                raise ValidationError("Could not fetch URL: unreadable Content-Length")
                            if declared_bytes > MAX_URL_DOWNLOAD_BYTES:
                                raise ValidationError("File at URL exceeds the 100 MB import limit")
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in response.aiter_bytes():
                            total += len(chunk)
                            if total > MAX_URL_DOWNLOAD_BYTES:
                                raise ValidationError("File at URL exceeds the 100 MB import limit")
                            chunks.append(chunk)
                        content = b"".join(chunks)
                        mime_type = (response.headers.get("content-type") or "").split(";")[0].strip() or None
                        file_name = _filename_from_response(
                            urlparse(current), response.headers.get("content-disposition")
                        )
                        if not content:
                            raise ValidationError("The URL returned an empty file")
                        return content, file_name, mime_type
                raise ValidationError("Too many redirects")
        except ValidationError:
            raise
        except httpx.HTTPStatusError as exc:
            raise ValidationError(f"Could not fetch URL (HTTP {exc.response.status_code})")
        except httpx.HTTPError as exc:
            raise ValidationError(f"Could not fetch URL: {exc}")

    @staticmethod
    async def _upload_bytes(bucket_name: str, gcs_path: str, content: bytes, content_type: str | None) -> None:
        """Upload in-memory bytes to storage (server-side, no browser involved).
        Patch point in tests."""
        from app.adapters.registry import get_storage_adapter

        adapter = get_storage_adapter()
        await adapter.write_bytes(
            adapter.build_uri(bucket_name, gcs_path), content, content_type=content_type or "application/octet-stream"
        )

    # --- URL import job (fetch decoupled from the request) -------------------

    @staticmethod
    async def create_url_import(
        session: AsyncSession,
        *,
        org_id: int,
        user_id: int,
        url: str,
        title: str | None,
        description: str | None,
        tag_ids: list[int],
    ):
        """Persist a pending URL-import job. The actual fetch is run later by a
        background task that reads the URL back from this row, so the user-supplied
        URL never flows straight into an outbound request in the request handler
        (matching the Reference Data importer and the glossary scan job)."""
        from app.models.lab_document import LabDocumentUrlImport

        row = LabDocumentUrlImport(
            organization_id=org_id,
            initiated_by_user_id=user_id,
            url=url,
            title=title,
            description=description,
            tag_ids=tag_ids or None,
            status="pending",
        )
        session.add(row)
        await session.flush()
        return row

    @staticmethod
    async def get_url_import(session: AsyncSession, *, org_id: int, import_id: int):
        from app.models.lab_document import LabDocumentUrlImport

        return (
            await session.execute(
                select(LabDocumentUrlImport).where(
                    LabDocumentUrlImport.id == import_id,
                    LabDocumentUrlImport.organization_id == org_id,
                )
            )
        ).scalar_one_or_none()

    @staticmethod
    async def run_url_import(session_factory, *, import_id: int, fetch_override=None) -> None:
        """Background executor for a URL import. Owns its DB session so it can run
        outside the request. Reads the URL from the persisted job row (not from the
        request), fetches it (SSRF-guarded), stores it, and creates the v1 document,
        recording success/failure on the job. ``fetch_override`` replaces the network
        fetch in tests."""
        from app.models.lab_document import LabDocumentUrlImport

        try:
            async with session_factory() as session:
                row = (
                    await session.execute(select(LabDocumentUrlImport).where(LabDocumentUrlImport.id == import_id))
                ).scalar_one()
                row.status = "running"
                org_id = row.organization_id
                user_id = row.initiated_by_user_id
                url = row.url  # read back from the DB, decoupled from the request
                title = row.title
                description = row.description
                tag_ids = list(row.tag_ids or [])
                await session.commit()

            async with session_factory() as session:
                doc_id = await LabDocumentUploadService._import_url_to_document(
                    session,
                    org_id=org_id,
                    user_id=user_id,
                    url=url,
                    title=title,
                    description=description,
                    tag_ids=tag_ids,
                    fetch_override=fetch_override,
                )
                await session.commit()

            async with session_factory() as session:
                row = (
                    await session.execute(select(LabDocumentUrlImport).where(LabDocumentUrlImport.id == import_id))
                ).scalar_one()
                row.status = "complete"
                row.document_id = doc_id
                row.completed_at = datetime.now(UTC)
                await session.commit()
        except Exception as exc:  # noqa: BLE001 - last-resort guard; nothing re-raised
            logger.exception("lab document URL import failed: import_id=%d", import_id)
            await LabDocumentUploadService._fail_url_import(session_factory, import_id, str(exc))

    @staticmethod
    @admits_writes
    async def _import_url_to_document(
        session: AsyncSession,
        *,
        org_id: int,
        user_id: int,
        url: str,
        title: str | None,
        description: str | None,
        tag_ids: list[int],
        fetch_override=None,
    ) -> int:
        """Fetch the URL (SSRF-guarded), store the bytes in GCS, and create the v1
        document. Returns the new document id."""
        from app.adapters.registry import get_storage_adapter
        from app.services.storage_write_admission import require_store_usable
        from app.services.upload_service import _new_checkpoint, _update_checkpoint

        await require_store_usable(session, "working")
        fetch = fetch_override or LabDocumentUploadService._fetch_url
        content, fetched_name, mime_type = await fetch(url)
        name = fetched_name or "document"
        token = str(uuid.uuid4())
        adapter = get_storage_adapter()
        bucket = await LabDocumentUploadService._get_working_bucket(session)
        gcs_path = f"{PREFIX}/uploads/{token}/{name}"
        gcs_uri = adapter.build_uri(bucket, gcs_path)
        # Recorded before the bytes are written: a server-side writer to the working bucket, and
        # everything filing needs, held in the database rather than in this process.
        await _new_checkpoint(
            id=token,
            organization_id=org_id,
            user_id=user_id,
            purpose="lab_document",
            kind="proxied",
            stage="transferring",
            filename=name,
            source_uri=gcs_uri,
            mime_type=mime_type,
        )
        try:
            await LabDocumentUploadService._upload_bytes(bucket, gcs_path, content, mime_type)
        except Exception:
            await _update_checkpoint(token, stage="failed", last_error_category="transfer_failed")
            raise
        await _update_checkpoint(token, stage="received", received_size=len(content))
        try:
            return await LabDocumentUploadService._file_imported(
                session,
                org_id=org_id,
                user_id=user_id,
                token=token,
                title=title,
                description=description,
                tag_ids=tag_ids,
            )
        except Exception:
            # Nothing was filed: settlement removes the imported bytes from their staging path.
            now = datetime.now(UTC)
            await _update_checkpoint(
                token,
                stage="cancelling",
                cancel_from_stage="received",
                last_error_category="cancelled",
                cancel_requested_at=now,
                next_reconcile_at=now,
            )
            raise

    @staticmethod
    async def _file_imported(
        session: AsyncSession,
        *,
        org_id: int,
        user_id: int,
        token: str,
        title: str | None,
        description: str | None,
        tag_ids: list[int],
    ) -> int:
        from sqlalchemy import update as sa_update

        from app.adapters.registry import get_storage_adapter
        from app.models.lab_document import LabDocumentVersion
        from app.services.lab_document_service import LabDocumentService

        adapter = get_storage_adapter()
        meta = await LabDocumentUploadService.read_metadata(session, upload_token=token, org_id=org_id)
        doc = await LabDocumentService.create_document(
            session,
            org_id=org_id,
            user_id=user_id,
            title=title or meta["file_name"],
            description=description,
            file_name=meta["file_name"],
            # "pending" is a sentinel bucket; the record is repointed at the real
            # versioned URI by place() immediately below, before any storage op.
            storage_uri=adapter.build_uri("pending", token),
            file_size_bytes=meta["size_bytes"],
            mime_type=meta["mime_type"],
            md5_checksum=meta["md5"],
            tag_ids=tag_ids,
        )
        dest_uri = await LabDocumentUploadService.place(
            session, upload_token=token, org_id=org_id, document_id=doc.id, version=1
        )
        doc.storage_uri = dest_uri
        await session.execute(
            sa_update(LabDocumentVersion)
            .where(LabDocumentVersion.document_id == doc.id, LabDocumentVersion.version_number == 1)
            .values(storage_uri=dest_uri, gcs_uri=dest_uri)
        )
        return doc.id

    @staticmethod
    async def _fail_url_import(session_factory, import_id: int, error: str) -> None:
        from app.models.lab_document import LabDocumentUrlImport

        try:
            async with session_factory() as session:
                row = (
                    await session.execute(select(LabDocumentUrlImport).where(LabDocumentUrlImport.id == import_id))
                ).scalar_one_or_none()
                if row is None or row.status in ("complete", "failed"):
                    return
                row.status = "failed"
                row.error_message = error[:4000]
                row.completed_at = datetime.now(UTC)
                await session.commit()
        except Exception:  # noqa: BLE001 - never raise from the guard
            logger.exception("failed to mark URL import failed: import_id=%d", import_id)

    @staticmethod
    async def read_metadata(
        session: AsyncSession,
        *,
        upload_token: str,
        org_id: int,
        user_id: int | None = None,
        intent: str | None = None,
        document_id: int | None = None,
    ) -> dict:
        """Name, type, observed size and trusted MD5 of a received upload, ready to file.

        Serializes filing of this upload for the caller's transaction. An upload still issued is
        confirmed with the provider first (a page that never called completion). A filed upload
        raises UploadAlreadyFiled when filed the same way again (``intent`` and, for a version,
        ``document_id``), and is refused for anything else. ``md5`` is always the MD5 of exactly the
        received bytes: an upload whose MD5 is not known yet raises ChecksumPending and nothing is
        filed. A server-side URL import (at most 100 MiB, already in the background) is read here."""
        from app.adapters.models import ObjectChanged, StorageObjectNotFound
        from app.adapters.registry import get_storage_adapter
        from app.services.upload_service import lock_upload

        await lock_upload(session, upload_token)
        checkpoint = await LabDocumentUploadService._load(session, org_id, upload_token, user_id)
        if checkpoint.stage == "filed":
            same = checkpoint.document_id is not None and (intent is None or checkpoint.document_intent == intent)
            if same and (document_id is None or checkpoint.document_id == document_id):
                raise UploadAlreadyFiled(checkpoint.document_id, checkpoint.document_version or 1)
            raise ConflictError("This upload was already saved as another document or version.")
        LabDocumentUploadService._refuse_ended(checkpoint)
        if checkpoint.stage == "issued":
            await LabDocumentUploadService._ensure_received(session, checkpoint, None)
            checkpoint = await LabDocumentUploadService._load(session, org_id, upload_token)
        adapter = get_storage_adapter()
        if not LabDocumentUploadService.trusted_md5(checkpoint):
            await LabDocumentUploadService._await_digest(session, adapter, checkpoint)
            checkpoint = await LabDocumentUploadService._load(session, org_id, upload_token)
        try:
            identity = await LabDocumentUploadService._current_copy(adapter, checkpoint)
        except StorageObjectNotFound:
            raise StateError(f"The uploaded document is missing from storage. Reference {checkpoint.reference}.")
        except ObjectChanged:
            await LabDocumentUploadService._refuse_changed(session, checkpoint)
        expected = checkpoint.expected_size
        if expected is not None and identity.size_bytes != expected:
            raise UploadIncomplete(
                f"The stored document is not the file that was sent. Nothing was saved. Reference {checkpoint.reference}."
            )
        return {
            "file_name": checkpoint.filename,
            "mime_type": checkpoint.mime_type,
            "size_bytes": identity.size_bytes,
            "md5": LabDocumentUploadService.trusted_md5(checkpoint),
        }

    @staticmethod
    async def _await_digest(session: AsyncSession, adapter, checkpoint: UploadCheckpoint) -> None:
        """Filing an upload whose MD5 is not known: a server-side import is read now; a browser
        upload waits for its read (scheduled now if nothing has scheduled it yet)."""
        from app.services.upload_service import _session_factory, _update_checkpoint

        factory = _session_factory()
        if checkpoint.kind == "proxied":
            await LabDocumentUploadService._record_digest(factory, adapter, checkpoint.id)
            await session.refresh(checkpoint)
            LabDocumentUploadService._refuse_ended(checkpoint)
            if LabDocumentUploadService.trusted_md5(checkpoint):
                return
        elif checkpoint.digest_due_at is None:
            await _update_checkpoint(checkpoint.id, digest_due_at=datetime.now(UTC))
        raise ChecksumPending("bioAF is checking the stored document. Nothing is saved yet; try again in a moment.")

    @staticmethod
    def _owner_metadata(checkpoint: UploadCheckpoint) -> dict[str, str]:
        """The server-owned tags a published copy of this upload carries (never client values)."""
        return {"bioaf-organization-id": str(checkpoint.organization_id), "bioaf-upload-id": checkpoint.id}

    @staticmethod
    def is_owned_copy(observation, checkpoint: UploadCheckpoint) -> bool:
        """Whether a published object is this upload's own copy: its server-owned tags, its size, and
        any comparable trusted MD5 all agree. A path, a name or a size alone never establishes it."""
        tags = observation.metadata or {}
        identity = observation.identity
        if any(tags.get(k) != v for k, v in LabDocumentUploadService._owner_metadata(checkpoint).items()):
            return False
        size = (
            checkpoint.source_observed_size if checkpoint.source_observed_size is not None else checkpoint.received_size
        )
        if size is not None and identity.size_bytes != size:
            return False
        trusted = LabDocumentUploadService.trusted_md5(checkpoint)
        if trusted and identity.native_md5 and identity.native_md5 != trusted:
            return False
        return True

    @staticmethod
    def published_locations(checkpoint: UploadCheckpoint) -> list[str]:
        """Every location a filing attempt of this upload may have published a copy to."""
        listed = [checkpoint.planned_destination, *(checkpoint.published_destinations or [])]
        return list(dict.fromkeys(uri for uri in listed if uri))

    @staticmethod
    async def _current_copy(adapter, checkpoint: UploadCheckpoint):
        """The received bytes now: at the upload's own staging path, or (after a filing whose reply
        was lost) the copy it published, proven by its owner tags. Never an object another upload
        wrote. Raises StorageObjectNotFound when neither exists.

        The staging object must still be exactly the version whose MD5 was established (same
        version, size and any native MD5): anything else raises ObjectChanged, so different bytes
        are never saved under the verified MD5."""
        from app.adapters.models import ObjectChanged, StorageObjectNotFound

        try:
            staged = await adapter.object_identity(checkpoint.source_uri)
        except StorageObjectNotFound:
            staged = None
        if staged is not None:
            trusted = LabDocumentUploadService.trusted_md5(checkpoint)
            if (
                (checkpoint.source_version is not None and staged.version != checkpoint.source_version)
                or (
                    checkpoint.source_observed_size is not None and staged.size_bytes != checkpoint.source_observed_size
                )
                or (trusted and staged.native_md5 and staged.native_md5 != trusted)
            ):
                raise ObjectChanged(checkpoint.source_uri)
            return staged
        for uri in LabDocumentUploadService.published_locations(checkpoint):
            try:
                observed = await adapter.inspect_object(uri)
            except StorageObjectNotFound:
                continue
            if LabDocumentUploadService.is_owned_copy(observed, checkpoint):
                return observed.identity
        raise StorageObjectNotFound(checkpoint.source_uri)

    @staticmethod
    async def place(
        session: AsyncSession,
        *,
        upload_token: str,
        org_id: int,
        document_id: int,
        version: int,
        intent: str | None = None,
    ) -> str:
        """Publish the received bytes at the version's own path and mark the upload filed as it.

        The path carries the upload's token, so two uploads filed as one version number never share
        an object. The copy is create-only and tagged with this upload's identity; the destination is
        recorded (committed) before the copy, so a filing whose reply is lost finds its own copy next
        time and never adopts another upload's. Publication is an admitted storage writer, refused
        while writes are paused. The filed state is written in the caller's transaction: it commits
        with the document record or not at all."""
        from app.adapters.registry import get_storage_adapter
        from app.services.storage_write_admission import (
            STORAGE_PAUSED,
            StorageWritesPaused,
            admitted,
            require_store_usable,
        )

        checkpoint = await LabDocumentUploadService._load(session, org_id, upload_token)
        adapter = get_storage_adapter()
        bucket = await LabDocumentUploadService._get_working_bucket(session)
        dest_uri = adapter.build_uri(bucket, f"{PREFIX}/{document_id}/v{version}/{checkpoint.id}/{checkpoint.filename}")
        async with admitted(session, error=StorageWritesPaused, message=STORAGE_PAUSED):
            await require_store_usable(session, "working")
            published, tracked = await LabDocumentUploadService._publish(session, adapter, checkpoint, dest_uri)
        checkpoint = await LabDocumentUploadService._load(session, org_id, upload_token)
        trusted = LabDocumentUploadService.trusted_md5(checkpoint)
        if trusted is None or (published.native_md5 and published.native_md5 != trusted):
            # The saved copy must be the bytes received, by the MD5 the records will carry.
            from app.services.upload_service import _session_factory

            await LabDocumentUploadService._fail_checksum(_session_factory(), checkpoint.id)
            logger.warning("Document upload %s: its published copy does not match; not saved", checkpoint.reference)
            await session.refresh(checkpoint)
            LabDocumentUploadService._refuse_ended(checkpoint)
        checkpoint.stage = "filed"
        checkpoint.planned_destination = dest_uri
        # Every other tracked copy confirmed gone is dropped; the saved copy and any not confirmed stay.
        checkpoint.published_destinations = tracked
        checkpoint.destination_version = published.version
        checkpoint.document_id = document_id
        checkpoint.document_version = version
        checkpoint.document_intent = intent or ("new_document" if version == 1 else "new_version")
        checkpoint.next_reconcile_at = None
        checkpoint.next_attempt_at = None
        checkpoint.digest_due_at = None
        await session.flush()
        return dest_uri

    @staticmethod
    async def _publish(session: AsyncSession, adapter, checkpoint: UploadCheckpoint, dest_uri: str):
        """Copy the upload's bytes to ``dest_uri`` (create-only, owner-tagged), then remove the copy
        it came from. Returns the published identity and the locations still to track."""
        from app.adapters.models import DestinationExists, ObjectChanged, StorageObjectNotFound
        from app.services.upload_service import _update_checkpoint

        try:
            source = await LabDocumentUploadService._current_copy(adapter, checkpoint)
        except StorageObjectNotFound:
            raise StateError(f"The uploaded document is missing from storage. Reference {checkpoint.reference}.")
        except ObjectChanged:
            await LabDocumentUploadService._refuse_changed(session, checkpoint)
        if source.uri == dest_uri:
            return source, LabDocumentUploadService.published_locations(checkpoint)
        # The destination joins the tracked locations before the copy (committed), and no location
        # leaves the list until its copy is confirmed gone: however attempts fail, every copy that may
        # exist stays known to recovery and cancellation.
        earlier = LabDocumentUploadService.published_locations(checkpoint)
        updates: dict = {"planned_destination": dest_uri, "published_destinations": [*earlier, dest_uri]}
        if checkpoint.source_observed_size is None and source.uri == checkpoint.source_uri:
            updates.update(
                source_observed_size=source.size_bytes,
                source_version=source.version,
                source_native_md5=source.native_md5,
            )
        await _update_checkpoint(checkpoint.id, **updates)
        await session.refresh(checkpoint)
        published = None
        for _attempt in range(2):
            try:
                observed = await adapter.inspect_object(dest_uri)
            except StorageObjectNotFound:
                observed = None
            if observed is None:
                try:
                    published = await adapter.copy_create_only(
                        source.uri,
                        dest_uri,
                        source_identity=source,
                        metadata=LabDocumentUploadService._owner_metadata(checkpoint),
                    )
                except DestinationExists:
                    continue  # created meanwhile: decide from what is actually there
                except ObjectChanged:
                    # The source changed between the check and the copy: not the verified bytes.
                    await LabDocumentUploadService._refuse_changed(session, checkpoint)
            elif LabDocumentUploadService.is_owned_copy(observed, checkpoint):
                published = observed.identity  # an earlier attempt's copy
            else:
                raise ConflictError("Another upload is stored where this version belongs. Try again.")
            break
        if published is None:
            raise ConflictError("Another upload is stored where this version belongs. Try again.")
        try:
            # Only this upload's own copy is removed, and only the exact version observed.
            await adapter.delete_if_unchanged(source)
        except ObjectChanged:
            logger.warning("Document upload %s: its earlier copy changed; kept", checkpoint.reference)
        kept = [dest_uri]
        for uri in earlier:
            if uri not in (dest_uri, source.uri) and not await LabDocumentUploadService._remove_owned_copy(
                adapter, checkpoint, uri
            ):
                kept.append(uri)
        return published, kept

    @staticmethod
    async def _remove_owned_copy(adapter, checkpoint: UploadCheckpoint, uri: str) -> bool:
        """Delete the object at ``uri`` only if its owner tags name this upload (exact version).

        True when no copy of this upload is left there; False when one may remain (keep tracking it)."""
        from app.adapters.models import ObjectChanged, StorageObjectNotFound

        try:
            observed = await adapter.inspect_object(uri)
        except StorageObjectNotFound:
            return True
        if not LabDocumentUploadService.is_owned_copy(observed, checkpoint):
            return True
        try:
            await adapter.delete_if_unchanged(observed.identity)
        except ObjectChanged:
            logger.warning("Document upload %s: an earlier published copy changed; kept", checkpoint.reference)
            return False
        return True

    # --- MD5 of received uploads storage did not report ----------------------

    @staticmethod
    async def record_due_digests(session_factory, *, limit: int = 5) -> int:
        """Read the MD5 of received document uploads whose storage reported none, from exactly the
        version received, so they can be saved. A failed read is retried with growing waits; bytes
        that changed or vanished, or a read that keeps failing, end the upload unsaved."""
        from app.adapters.registry import get_storage_adapter

        now = datetime.now(UTC)
        async with session_factory() as session:
            due = (
                (
                    await session.execute(
                        select(UploadCheckpoint.id)
                        .where(
                            UploadCheckpoint.purpose == "lab_document",
                            UploadCheckpoint.stage == "received",
                            UploadCheckpoint.digest_due_at.is_not(None),
                            UploadCheckpoint.digest_due_at <= now,
                        )
                        .order_by(UploadCheckpoint.digest_due_at)
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
        recorded = 0
        adapter = get_storage_adapter()
        for token in due:
            recorded += await LabDocumentUploadService._record_digest(session_factory, adapter, token)
        return recorded

    @staticmethod
    async def _claim_digest(session_factory, token: str) -> int | None:
        """Take sole ownership of the next read of this upload's MD5, or None when it is not due,
        already known, or another reader holds it. One conditional statement, so the background job
        and an inline completion never read the same upload at once. Each claim counts as an
        attempt and holds a lease that the read extends while it makes progress."""
        from sqlalchemy import or_, update

        now = datetime.now(UTC)
        async with session_factory() as session:
            claimed = await session.scalar(
                update(UploadCheckpoint)
                .where(
                    UploadCheckpoint.id == token,
                    UploadCheckpoint.purpose == "lab_document",
                    UploadCheckpoint.stage == "received",
                    UploadCheckpoint.source_native_md5.is_(None),
                    UploadCheckpoint.source_streamed_md5.is_(None),
                    or_(UploadCheckpoint.digest_due_at.is_(None), UploadCheckpoint.digest_due_at <= now),
                )
                .values(attempts=UploadCheckpoint.attempts + 1, digest_due_at=now + DIGEST_LEASE)
                .returning(UploadCheckpoint.attempts)
            )
            await session.commit()
        return claimed

    @staticmethod
    def _owned_by(token: str, claim: int):
        """The conditions under which a reader's outcome may still be written: its claim is the
        current one and no MD5 has been recorded."""
        return (
            UploadCheckpoint.id == token,
            UploadCheckpoint.stage == "received",
            UploadCheckpoint.attempts == claim,
            UploadCheckpoint.source_native_md5.is_(None),
            UploadCheckpoint.source_streamed_md5.is_(None),
        )

    @staticmethod
    async def _record_digest(session_factory, adapter, token: str) -> int:
        """Claim, read and record the MD5 of exactly the received version. Returns 1 when recorded.

        Reads with no session held. Every outcome (the MD5, a retry, a failure) is written by one
        conditional statement that requires this reader's claim and no recorded MD5, so a stale
        reader can neither overwrite nor invalidate a result another reader recorded."""
        from sqlalchemy import update

        from app.adapters.models import ObjectChanged, ObjectIdentity, StorageObjectNotFound

        claim = await LabDocumentUploadService._claim_digest(session_factory, token)
        if claim is None:
            return 0
        async with session_factory() as session:
            checkpoint = await session.get(UploadCheckpoint, token)
            uri, version = checkpoint.source_uri, checkpoint.source_version
            size, expected = checkpoint.source_observed_size, checkpoint.expected_size
        owned = LabDocumentUploadService._owned_by(token, claim)
        last_renewal = datetime.now(UTC)

        async def renew_lease(_bytes_done: int) -> None:
            nonlocal last_renewal
            now = datetime.now(UTC)
            if now - last_renewal < DIGEST_LEASE / 10:
                return
            last_renewal = now
            async with session_factory() as session:
                await session.execute(update(UploadCheckpoint).where(*owned).values(digest_due_at=now + DIGEST_LEASE))
                await session.commit()

        native = None
        try:
            if version is None or size is None:
                # Never observed (a server-side import): observe it now, then read that version.
                identity = await adapter.object_identity(uri)
                native = identity.native_md5
            else:
                identity = ObjectIdentity(uri=uri, size_bytes=size, version=version)
            if expected is not None and identity.size_bytes != expected:
                raise ObjectChanged(uri)
            md5_hex = native or (await adapter.stream_md5(identity, on_progress=renew_lease)).hex
        except (ObjectChanged, StorageObjectNotFound):
            logger.warning("Document upload %s changed or vanished before it was read; not saved", token)
            await LabDocumentUploadService._fail_checksum(session_factory, token, owned=owned)
            return 0
        except Exception as exc:
            logger.warning("Document checksum read deferred (error_type=%s)", type(exc).__name__)
            await LabDocumentUploadService._defer_digest(session_factory, token, claim)
            return 0
        values: dict = {
            "source_observed_size": identity.size_bytes,
            "source_version": identity.version,
            "digest_due_at": None,
        }
        values["source_native_md5" if native else "source_streamed_md5"] = md5_hex
        async with session_factory() as session:
            # Any reader of the pinned version computes the same MD5, so a success needs only that
            # none is recorded yet; failures, by contrast, need the current claim.
            result = await session.execute(
                update(UploadCheckpoint)
                .where(
                    UploadCheckpoint.id == token,
                    UploadCheckpoint.stage == "received",
                    UploadCheckpoint.source_version.is_(None) | (UploadCheckpoint.source_version == identity.version),
                    UploadCheckpoint.source_native_md5.is_(None),
                    UploadCheckpoint.source_streamed_md5.is_(None),
                )
                .values(**values)
            )
            await session.commit()
        return result.rowcount or 0

    @staticmethod
    async def _defer_digest(session_factory, token: str, claim: int) -> None:
        """This reader's read failed for an operational reason: try again later, or end the upload
        unsaved once it has used every attempt. Nothing happens if the claim is stale."""
        from sqlalchemy import update

        if claim >= MAX_DIGEST_ATTEMPTS:
            owned = LabDocumentUploadService._owned_by(token, claim)
            await LabDocumentUploadService._fail_checksum(session_factory, token, owned=owned)
            return
        async with session_factory() as session:
            await session.execute(
                update(UploadCheckpoint)
                .where(*LabDocumentUploadService._owned_by(token, claim))
                .values(digest_due_at=datetime.now(UTC) + _digest_retry_delay(claim))
            )
            await session.commit()

    @staticmethod
    async def _fail_checksum(session_factory, token: str, *, owned=None) -> None:
        """End a received upload unsaved: its bytes cannot be confirmed. Settlement removes them.

        A reader passes ``owned`` (its claim, and no MD5 recorded), so a stale read never fails an
        upload another reader verified. Filing passes nothing: it found the verified bytes changed."""
        from sqlalchemy import update

        now = datetime.now(UTC)
        where = owned or (UploadCheckpoint.id == token, UploadCheckpoint.stage == "received")
        async with session_factory() as session:
            await session.execute(
                update(UploadCheckpoint)
                .where(*where)
                .values(
                    stage="cancelling",
                    cancel_from_stage="received",
                    last_error_category="checksum_failed",
                    cancel_requested_at=now,
                    next_reconcile_at=now,
                    digest_due_at=None,
                )
            )
            await session.commit()
