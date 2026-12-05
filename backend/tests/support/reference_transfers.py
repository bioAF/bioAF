"""Shared fixtures for Reference Dataset transfer tests: one references bucket on GCS (with and
without a native MD5) or on the real S3 adapter over ``FakeS3``, and a browser that sends bytes."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import patch

from sqlalchemy import text

from tests.support.document_uploads import GcsSessionStore, browser_send_parts

REFS = "bioaf-references-test"
BASE = "/api/references"
PROVIDERS = ["gcs_native", "gcs_no_native", "s3"]


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def data_of(size: int, seed: int = 0) -> bytes:
    block = bytes((i * 31 + 7 + seed) % 251 for i in range(4096))
    return (block * (size // 4096 + 1))[:size]


async def configure_refs_bucket(session) -> None:
    await session.execute(
        text(
            "INSERT INTO platform_config (key, value, updated_at) VALUES ('references_bucket_name', :v, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        ).bindparams(v=REFS)
    )
    await session.commit()


def s3_adapter(mode_adapter_factory, monkeypatch):
    from app.adapters.storage.s3 import S3StorageProvider
    from app.settings_contract import ComputeMode
    from tests.support.fake_s3 import FakeS3

    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"
    fake = FakeS3(versioning=True)

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None: fake)
    adapter.fake = fake
    return adapter


@contextmanager
def provider(name: str, mode_adapter_factory, monkeypatch):
    """Yields (adapter, send) where ``await send(client, token, reference_id, slot, data)`` sends one
    file's bytes as the page would and returns the completion body (S3 parts, else None)."""
    if name.startswith("gcs"):
        adapter = GcsSessionStore(REFS)
        adapter.reports_md5 = name == "gcs_native"

        async def send_chunks(client, token, reference_id, slot, data):
            adapter.send_file(slot["upload"]["url"], data)
            return None

        with patch("app.adapters.registry.get_storage_adapter", return_value=adapter):
            yield adapter, send_chunks
        return

    s3 = s3_adapter(mode_adapter_factory, monkeypatch)

    async def send_parts(client, token, reference_id, slot, data):
        part_size = slot["upload"]["part_size"]
        numbers = list(range(1, max(1, -(-len(data) // part_size)) + 1))
        signed = await client.post(
            f"{BASE}/{reference_id}/uploads/{slot['upload_token']}/parts",
            json={"part_numbers": numbers},
            headers=auth(token),
        )
        assert signed.status_code == 200, signed.text
        return browser_send_parts(s3.fake, signed.json()["urls"], data, part_size)

    with patch("app.adapters.registry.get_storage_adapter", return_value=s3):
        yield s3, send_parts


async def stored_bytes(adapter, uri: str) -> bytes:
    return await adapter.read_bytes(uri)


async def run_digests() -> int:
    from app import database
    from app.services.upload_digests import record_due_digests

    return await record_due_digests(database.async_session_factory)


async def settle_all() -> None:
    from app import database
    from app.services.upload_settlement import reconcile_due

    await reconcile_due(database.async_session_factory, limit=100)


class StubReferenceStore(GcsSessionStore):
    """A references bucket whose sessions are GCS-style and whose landed objects report the native
    MD5 a test names (for tests written against bucket listings with chosen MD5 values)."""

    def __init__(self, bucket: str = "bioaf-references-test"):
        super().__init__(bucket)
        self.native: dict[str, str] = {}
        # Objects too large to hold in a test: their size only (they carry a native MD5).
        self.sizes: dict[str, int] = {}

    def _identity(self, uri):
        identity = super()._identity(uri)
        if uri in self.sizes:
            identity = identity.model_copy(update={"size_bytes": self.sizes[uri]})
        if uri in self.native:
            return identity.model_copy(update={"native_md5": self.native[uri]})
        return identity

    async def list_objects(self, uri_prefix, *, recursive=True, include_versions=False, max_results=None):
        from app.adapters.models import StoredObject

        return [
            StoredObject(filename=uri.rsplit("/", 1)[-1], storage_uri=uri, size_bytes=self._identity(uri).size_bytes)
            for uri in sorted(self.objects)
            if uri.startswith(uri_prefix)
        ]

    async def begin_upload_session(self, uri, *, content_type="application/octet-stream", size_bytes=None, origin=None):
        grant = await super().begin_upload_session(uri, content_type=content_type, size_bytes=size_bytes, origin=origin)
        _bucket, key = self.parse_uri(uri)
        url = f"https://storage.googleapis.com/upload/storage/v1/b/{_bucket}/o?uploadType=resumable&upload_id=stub-{key.replace('/', '-')}"
        self.sessions[url] = self.sessions.pop(grant.handle)
        return grant.model_copy(update={"handle": url, "url": url})

    def land(self, uri: str, size: int, md5: str | None) -> None:
        """Storage now holds ``size`` bytes at ``uri`` (the session for it finished). An object over
        1 MiB is kept by size only and must carry a native MD5."""
        held = size if size <= 1024 * 1024 else 1
        for url, session in self.sessions.items():
            if session["uri"] == uri:
                session["data"] = bytearray(b"\0" * held)
                self._store(url)
                break
        else:
            self.put(uri, b"\0" * held)
        if held != size:
            assert md5, "a size-only test object needs a native MD5"
            self.sizes[uri] = size
        if md5:
            self.native[uri] = md5


@contextmanager
def stub_reference_store(bucket: str = "bioaf-references-test"):
    store = StubReferenceStore(bucket)
    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        yield store


@contextmanager
def landed(blobs, bucket: str = "bioaf-references-test"):
    """Storage holds each ``blob`` (``.name`` key, ``.size``, ``.md5``) in the patched store."""
    from app.adapters.registry import get_storage_adapter

    store = get_storage_adapter()
    for blob in blobs:
        store.land(f"gs://{bucket}/{blob.name}", int(blob.size), getattr(blob, "md5_hash", None))
    yield store


class ImportCapableStore(GcsSessionStore):
    """A GCS-like references bucket with everything a URL import and recovery use: create-only
    writes, pinned version reads, forward-only stream uploads, listing."""

    def __init__(self, bucket: str = REFS):
        super().__init__(bucket)
        self.deny_listing = False

    async def write_bytes_create_only(self, uri, data, *, content_type="application/octet-stream"):
        from app.adapters.models import DestinationExists

        if uri in self.objects:
            raise DestinationExists(uri)
        self.put(uri, bytes(data))
        return await self.object_identity(uri)

    async def read_version(self, identity, *, max_bytes):
        from app.adapters.models import ObjectChanged

        if identity.size_bytes > max_bytes:
            raise ValueError("too large")
        obj = self.objects.get(identity.uri)
        if obj is None or obj.version != identity.version or len(obj.data) != identity.size_bytes:
            raise ObjectChanged(identity.uri)
        return obj.data

    async def upload_file(self, uri, file_obj, *, content_type=None, metadata=None, size_bytes=None, on_session=None):
        """A GCS-like streamed upload: no session to record (a resumable session expires by itself),
        and a stream whose length differs from the declared size publishes nothing."""
        import asyncio

        def read_all() -> bytes:  # off the event loop, as every real adapter reads its source
            parts = []
            while True:
                piece = file_obj.read(64 * 1024)
                if not piece:
                    break
                parts.append(piece)
            return b"".join(parts)

        data = await asyncio.to_thread(read_all)
        if size_bytes is not None and len(data) != size_bytes:
            raise ValueError(f"declared {size_bytes} bytes, got {len(data)}")
        self.put(uri, data, metadata)

    async def list_objects(self, uri_prefix, *, recursive=True, include_versions=False, max_results=None):
        from app.adapters.models import StoredObject

        if self.deny_listing:
            raise PermissionError("403 storage.objects.list denied")
        return [
            StoredObject(filename=uri.rsplit("/", 1)[-1], storage_uri=uri, size_bytes=len(obj.data))
            for uri, obj in sorted(self.objects.items())
            if uri.startswith(uri_prefix)
        ]


@contextmanager
def import_provider(name: str, mode_adapter_factory, monkeypatch):
    """Yields an adapter for URL import tests: GCS-like with or without a native MD5, or real S3."""
    if name.startswith("gcs"):
        store = ImportCapableStore(REFS)
        store.reports_md5 = name == "gcs_native"
        with patch("app.adapters.registry.get_storage_adapter", return_value=store):
            yield store
        return
    s3 = s3_adapter(mode_adapter_factory, monkeypatch)
    with patch("app.adapters.registry.get_storage_adapter", return_value=s3):
        yield s3


async def as_pre_upgrade(session, dataset_id: int) -> None:
    """Make a dataset look like one stuck before transfer operations existed: no operation, so
    recovery (not the import's own resume) is the way to finish it."""
    from sqlalchemy import text

    await session.execute(
        text("UPDATE reference_datasets SET transfer_operation = NULL WHERE id = :id"), {"id": dataset_id}
    )
    await session.commit()
