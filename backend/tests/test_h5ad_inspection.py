"""h5ad inspection is bounded, runs off the event loop, and tells unreadable apart from incompatible.

The size is checked before any download (nothing larger than the viewer's 20 GiB dataset volume moves),
download and read share one deadline, and the object's version must be the same after the download as
before it (a replacement during inspection is unreadable, never a mix of versions). The response keeps
its shape: unreadable answers ``unable to inspect file``; missing embeddings is a readable, incompatible
dataset.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import h5py
import numpy as np
import pytest

from app.adapters.models import ObjectIdentity
from app.services import h5ad_inspector

URI = "gs://bioaf-results-test/x/data.h5ad"


def _h5ad(path, *, umap: bool) -> bytes:
    with h5py.File(path, "w") as f:
        f.create_dataset("X", data=np.zeros((3, 2)))
        obsm = f.create_group("obsm")
        if umap:
            obsm.create_dataset("X_umap", data=np.zeros((3, 2)))
    return path.read_bytes()


class _Store:
    def __init__(self, data: bytes, *, size=None, versions=("v1", "v1")):
        self.data = data
        self.size = len(data) if size is None else size
        self.versions = list(versions)
        self.downloads = 0

    async def object_identity(self, uri):
        return ObjectIdentity(uri=uri, size_bytes=self.size, version=self.versions.pop(0))

    async def download_to_filename(self, uri, local_path):
        self.downloads += 1
        with open(local_path, "wb") as out:
            out.write(self.data)


async def _inspect(store):
    with patch("app.adapters.registry.get_storage_adapter", return_value=store):
        return await h5ad_inspector.inspect_h5ad(URI)


@pytest.mark.asyncio
async def test_a_compatible_dataset_is_ready(tmp_path):
    info = await _inspect(_Store(_h5ad(tmp_path / "a.h5ad", umap=True)))
    assert info["cellxgene_ready"] is True and info["cell_count"] == 3 and info["gene_count"] == 2


@pytest.mark.asyncio
async def test_missing_embeddings_is_incompatible_not_unreadable(tmp_path):
    info = await _inspect(_Store(_h5ad(tmp_path / "b.h5ad", umap=False)))
    assert info["cellxgene_ready"] is False
    assert info["missing"] != "unable to inspect file" and "embeddings" in info["missing"]


@pytest.mark.asyncio
async def test_an_oversized_object_is_refused_before_any_download(tmp_path):
    store = _Store(b"x", size=h5ad_inspector.MAX_INSPECT_BYTES + 1)
    info = await _inspect(store)
    assert info["missing"] == "unable to inspect file" and store.downloads == 0


@pytest.mark.asyncio
async def test_an_object_replaced_during_inspection_is_unreadable(tmp_path):
    store = _Store(_h5ad(tmp_path / "c.h5ad", umap=True), versions=("v1", "v2"))
    info = await _inspect(store)
    assert info["missing"] == "unable to inspect file"


@pytest.mark.asyncio
async def test_bytes_that_are_not_hdf5_are_unreadable():
    info = await _inspect(_Store(b"not an hdf5 file"))
    assert info["missing"] == "unable to inspect file"


@pytest.mark.asyncio
async def test_the_hdf5_read_runs_off_the_event_loop(tmp_path):
    import asyncio

    calls = []
    real = asyncio.to_thread

    async def recording(fn, *a, **k):
        calls.append(fn.__name__)
        return await real(fn, *a, **k)

    with patch("asyncio.to_thread", recording):
        await _inspect(_Store(_h5ad(tmp_path / "d.h5ad", umap=True)))
    assert "_inspect_local_h5ad" in calls


@pytest.mark.asyncio
async def test_a_deleted_file_is_not_inspected(client, session, admin_user, admin_token):
    from datetime import datetime, timezone

    from app.models.file import File

    f = File(
        organization_id=admin_user.organization_id,
        storage_uri=URI,
        filename="data.h5ad",
        file_type="h5ad",
        deleted_at=datetime.now(timezone.utc),
    )
    session.add(f)
    await session.commit()
    with patch.object(h5ad_inspector, "inspect_h5ad", AsyncMock()) as inspect:
        response = await client.get(
            f"/api/cellxgene/inspect/{f.id}", headers={"Authorization": f"Bearer {admin_token}"}
        )
    assert response.status_code == 404
    inspect.assert_not_awaited()
