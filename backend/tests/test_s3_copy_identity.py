"""A create-only S3 copy returns the identity it published, never a later object under the name.

Eighth review, finding 1. The adapter returned the identity of a HEAD made after the copy, so a
replacement written between publication and that HEAD was reported as the published copy (and a
File move then carried the replacement's version into first readiness). The identity now comes
from the CopyObject / CompleteMultipartUpload response: the version id on a versioned bucket, the
returned ETag (a condition, not a checksum) otherwise. A destination that no longer matches is
refused before the caller can discard its source. GCS returns the rewrite's generation and, since
the ninth review (finding 3), refuses the same replacement in the same way.
"""

from __future__ import annotations

import pytest

from app.adapters.models import ObjectChanged
from app.adapters.storage import s3 as s3_module
from app.adapters.storage.s3 import S3StorageProvider
from app.settings_contract import ComputeMode
from tests.support.fake_s3 import FakeS3

pytestmark = pytest.mark.asyncio

SRC = "s3://bk/src/report.html"
DST = "s3://bk/dst/report.html"


@pytest.fixture(params=[True, False], ids=["versioned", "unversioned"])
def s3(request, mode_adapter_factory, monkeypatch):
    adapter = mode_adapter_factory(S3StorageProvider, org_slug="t", mode=ComputeMode.KUBERNETES)
    adapter._region = "us-east-1"
    fake = FakeS3(versioning=request.param)

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_s3_client", lambda credentials=None, **_: fake)
    fake.put("bk", "src/report.html", b"<html>original report</html>")
    return adapter, fake


@pytest.fixture(params=["single", "multipart"])
def copy_path(request, monkeypatch):
    if request.param == "multipart":
        monkeypatch.setattr(s3_module, "_SINGLE_COPY_MAX", 4)
        monkeypatch.setattr(s3_module, "_COPY_PART", 8)
    return request.param


async def test_the_returned_identity_is_the_published_copy(s3, copy_path):
    adapter, fake = s3
    source = await adapter.object_identity(SRC)
    published = await adapter.copy_create_only(SRC, DST, source_identity=source)
    stored = fake.objects[("bk", "dst/report.html")]
    expected = f"versionid:{stored.version_id}" if stored.version_id else f"etag:{stored.etag}"
    assert published.version == expected
    assert published.size_bytes == len(b"<html>original report</html>")


async def test_a_replacement_right_after_publication_is_refused(s3, copy_path, monkeypatch):
    adapter, fake = s3
    source = await adapter.object_identity(SRC)
    original_head = fake.head_object
    replaced = {"done": False}

    def head(Bucket, Key, **kw):
        if Key == "dst/report.html" and not replaced["done"]:
            replaced["done"] = True
            fake.put(Bucket, Key, b"<html>replaced, same size</html>"[: len(b"<html>original report</html>")])
        return original_head(Bucket=Bucket, Key=Key, **kw)

    monkeypatch.setattr(fake, "head_object", head)
    with pytest.raises(ObjectChanged):
        await adapter.copy_create_only(SRC, DST, source_identity=source)


@pytest.fixture(params=[True, False], ids=["versioned", "unversioned"])
def gcs(request, mode_adapter_factory, monkeypatch):
    from app.adapters.storage.gcs import GcsStorageProvider
    from tests.support.fake_gcs import FakeClient, FakeGcs

    adapter = mode_adapter_factory(GcsStorageProvider, mode=ComputeMode.KUBERNETES)
    fake = FakeGcs(versioning=request.param)

    async def creds():
        return None

    monkeypatch.setattr(adapter, "_get_credentials", creds)
    monkeypatch.setattr(adapter, "_get_gcs_client", lambda credentials=None: FakeClient(fake))
    fake.put("bk", "src/report.html", b"<html>original report</html>")
    return adapter, fake


async def test_gcs_returns_the_published_generation(gcs):
    adapter, fake = gcs
    source = await adapter.object_identity("gs://bk/src/report.html")
    published = await adapter.copy_create_only(
        "gs://bk/src/report.html", "gs://bk/dst/report.html", source_identity=source
    )
    assert published.version == f"generation:{fake.get('bk', 'dst/report.html').generation}"


async def test_gcs_refuses_a_replacement_right_after_publication(gcs):
    adapter, fake = gcs
    source = await adapter.object_identity("gs://bk/src/report.html")
    fake.after_publish = lambda: fake.put("bk", "dst/report.html", b"<html>replaced, same size</html>"[:28])
    with pytest.raises(ObjectChanged):
        await adapter.copy_create_only("gs://bk/src/report.html", "gs://bk/dst/report.html", source_identity=source)
