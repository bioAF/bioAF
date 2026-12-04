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

    def _identity(self, uri):
        identity = super()._identity(uri)
        if uri in self.native:
            return identity.model_copy(update={"native_md5": self.native[uri]})
        return identity

    async def begin_upload_session(self, uri, *, content_type="application/octet-stream", size_bytes=None, origin=None):
        grant = await super().begin_upload_session(uri, content_type=content_type, size_bytes=size_bytes, origin=origin)
        _bucket, key = self.parse_uri(uri)
        url = f"https://storage.googleapis.com/upload/storage/v1/b/{_bucket}/o?uploadType=resumable&upload_id=stub-{key.replace('/', '-')}"
        self.sessions[url] = self.sessions.pop(grant.handle)
        return grant.model_copy(update={"handle": url, "url": url})

    def land(self, uri: str, size: int, md5: str | None) -> None:
        """Storage now holds ``size`` bytes at ``uri`` (the session for it finished)."""
        for url, session in self.sessions.items():
            if session["uri"] == uri:
                session["data"] = bytearray(b"\0" * size)
                self._store(url)
                break
        else:
            self.put(uri, b"\0" * size)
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
