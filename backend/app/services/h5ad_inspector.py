"""Lightweight h5ad file inspector.

Reads HDF5 group metadata from storage to determine cellxgene compatibility
(requires obsm embeddings like X_umap or X_tsne). Downloads the file to
a temp file for h5py to read -- runs on demand per file, not in bulk.
"""

import logging
import os
import tempfile

import h5py

logger = logging.getLogger("bioaf.h5ad_inspector")

# Embeddings that cellxgene can use as layouts
KNOWN_EMBEDDINGS = {"X_umap", "X_tsne", "X_pca", "X_draw_graph_fa", "X_diffmap"}


# Inspection downloads the whole object to scratch space; anything larger than the viewer's own dataset
# volume (20 GiB) could not be served either, and is refused before any bytes move.
MAX_INSPECT_BYTES = 20 * 1024**3
INSPECT_TIMEOUT_SECONDS = 15 * 60

_UNINSPECTABLE = {
    "embeddings": [],
    "cell_count": 0,
    "gene_count": 0,
    "cellxgene_ready": False,
    "missing": "unable to inspect file",
}


async def inspect_h5ad(gcs_uri: str) -> dict:
    """Inspect an h5ad file in storage and return metadata.

    Returns dict with:
        - embeddings: list of obsm keys (e.g. ["X_umap", "X_pca"])
        - cell_count: number of observations (rows)
        - gene_count: number of variables (columns)
        - cellxgene_ready: bool, True if at least one 2D embedding exists
        - missing: human-readable description of what's missing, or None

    Bounded: the object's size is checked before download, the download and the HDF5 read share one
    deadline, and the read runs off the event loop. An unreadable object (too large, missing, denied,
    replaced during inspection, not HDF5) answers ``unable to inspect file``, as before; the internal
    reason is logged, kept apart from an incompatible dataset (missing embeddings).
    """
    import asyncio

    try:
        return await asyncio.wait_for(_inspect(gcs_uri), timeout=INSPECT_TIMEOUT_SECONDS)
    except Exception as e:
        logger.warning("h5ad inspection unreadable (reason=%s)", _reason(e))
        return dict(_UNINSPECTABLE)


class _Unreadable(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _reason(exc: BaseException) -> str:
    if isinstance(exc, _Unreadable):
        return exc.reason
    if isinstance(exc, TimeoutError):
        return "deadline"
    return type(exc).__name__


async def _inspect(gcs_uri: str) -> dict:
    import asyncio

    from app.adapters.registry import get_storage_adapter

    adapter = get_storage_adapter()
    before = await adapter.object_identity(gcs_uri)
    if before.size_bytes and before.size_bytes > MAX_INSPECT_BYTES:
        raise _Unreadable("too_large")
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(suffix=".h5ad")
        os.close(fd)
        await adapter.download_to_filename(gcs_uri, tmp_path)
        after = await adapter.object_identity(gcs_uri)
        if after.version != before.version:
            # Replaced during inspection: the bytes read may be neither version.
            raise _Unreadable("replaced")
        try:
            return await asyncio.to_thread(_inspect_local_h5ad, tmp_path)
        except OSError as exc:
            raise _Unreadable("not_hdf5") from exc
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


def _inspect_local_h5ad(path: str) -> dict:
    """Read HDF5 metadata from a local h5ad file path."""
    with h5py.File(path, "r") as f:
        obsm_keys = list(f["obsm"].keys()) if "obsm" in f else []

        cell_count = 0
        if "X" in f:
            x = f["X"]
            if hasattr(x, "shape"):
                cell_count = x.shape[0]
        if cell_count == 0 and "obs" in f:
            cell_count = f["obs"].attrs.get("_index_length", 0)

        gene_count = 0
        if "X" in f:
            x = f["X"]
            if hasattr(x, "shape") and len(x.shape) > 1:
                gene_count = x.shape[1]
        if gene_count == 0 and "var" in f:
            gene_count = f["var"].attrs.get("_index_length", 0)

    embeddings = [k for k in obsm_keys if k.startswith("X_")]
    has_layout = any(k in KNOWN_EMBEDDINGS for k in embeddings)

    missing_parts = []
    if not has_layout:
        missing_parts.append("embeddings (UMAP/t-SNE)")

    return {
        "embeddings": embeddings,
        "cell_count": cell_count,
        "gene_count": gene_count,
        "cellxgene_ready": has_layout,
        "missing": ", ".join(missing_parts) if missing_parts else None,
    }
