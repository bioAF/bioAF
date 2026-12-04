"""Versioned listing and deletion helpers shared by the object-store adapters.

The SDK-specific parts (S3 version ids and delete markers, GCS generations) stay in each adapter;
this module holds only what is the same for every backend: the local store, which keeps one
current file per key and no history, and the batch size the teardown pages by.
"""

from __future__ import annotations

from app.adapters.models import (
    ObjectVersion,
    ObjectVersionKind,
    ObjectVersionPage,
    VersionDeleteOutcome,
    VersionDeleteResult,
)

# S3 caps one ListObjectVersions page and one DeleteObjects call at 1000 entries; GCS pages use the
# same size so the teardown bounds its memory the same way on both.
VERSION_PAGE_SIZE = 1000
LOCAL_VERSION = "local:current"


def local_version_page(fs, uri_prefix: str) -> ObjectVersionPage:
    """The local store's one page: each file is its key's only, current version."""
    return ObjectVersionPage(
        versions=[
            ObjectVersion(
                uri=o.storage_uri,
                version=LOCAL_VERSION,
                kind=ObjectVersionKind.OBJECT,
                size_bytes=o.size_bytes,
                is_latest=True,
            )
            for o in fs.list(uri_prefix, recursive=True, max_results=None)
        ]
    )


def delete_local_versions(fs, versions: list[ObjectVersion]) -> list[VersionDeleteResult]:
    results = []
    for v in versions:
        if v.version != LOCAL_VERSION:
            results.append(VersionDeleteResult(version=v, outcome=VersionDeleteOutcome.REFUSED, reason="not_a_version"))
            continue
        try:
            fs.delete(v.uri)
            results.append(VersionDeleteResult(version=v, outcome=VersionDeleteOutcome.DELETED))
        except Exception as exc:  # noqa: BLE001 - reported, never raised
            results.append(
                VersionDeleteResult(version=v, outcome=VersionDeleteOutcome.UNKNOWN, reason=type(exc).__name__)
            )
    return results
