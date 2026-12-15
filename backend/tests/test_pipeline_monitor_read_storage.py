"""Parity tests for the Custom Pipeline file read the monitor serves logs and reports from.

The read goes through the storage adapter, bounded (``read_current`` with a byte limit) rather than
an unbounded ``read_text``. Behavior contract preserved: the object's text on success, nothing for a
URI that is not a storage object (without calling the adapter), nothing when the object is missing,
and nothing on any other error. Ownership of the URI is checked before this read
(test_pipeline_run_artifact_access.py).
"""

from unittest.mock import AsyncMock

import pytest

from app.adapters.models import CurrentObject, StorageObjectNotFound
from app.adapters.storage.retained_text import DIAGNOSTIC_MAX_BYTES, RetainedOutcome, read_retained_text


@pytest.mark.asyncio
async def test_returns_text_via_adapter():
    adapter = AsyncMock()
    adapter.read_current.return_value = CurrentObject(
        uri="gs://bucket/path/log.txt", data=b"log contents", condition="generation:1"
    )
    result = await read_retained_text(adapter, "gs://bucket/path/log.txt")
    assert (result.outcome, result.text) == (RetainedOutcome.FOUND, "log contents")
    adapter.read_current.assert_awaited_once_with("gs://bucket/path/log.txt", max_bytes=DIAGNOSTIC_MAX_BYTES)


@pytest.mark.asyncio
async def test_non_object_uri_returns_nothing_without_calling_adapter():
    adapter = AsyncMock()
    result = await read_retained_text(adapter, "/local/path")
    assert result.text is None
    adapter.read_current.assert_not_called()


@pytest.mark.asyncio
async def test_missing_object_returns_nothing():
    adapter = AsyncMock()
    adapter.read_current.side_effect = StorageObjectNotFound("gs://b/x")
    result = await read_retained_text(adapter, "gs://b/x")
    assert (result.outcome, result.text) == (RetainedOutcome.ABSENT, None)


@pytest.mark.asyncio
async def test_other_error_returns_nothing():
    adapter = AsyncMock()
    adapter.read_current.side_effect = RuntimeError("boom")
    result = await read_retained_text(adapter, "gs://b/x")
    assert (result.outcome, result.text) == (RetainedOutcome.UNAVAILABLE, None)
