"""An import output's provider upload session is forgotten only once storage confirms it ended.

Settlement and the import's own retry abort a recorded session (an S3 multipart upload a crash or a
failed abort left open). Until the provider answers ENDED (or COMPLETED, whose object is then removed
as an owned copy), the id stays on the upload record and the cleanup is retried. No database.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.adapters.models import UploadSessionState, UploadSessionStatus
from app.services import upload_settlement


class _Adapter:
    def __init__(self, state: UploadSessionState):
        self.state = state
        self.cancelled: list[str] = []

    async def cancel_upload_session(self, uri, handle):
        self.cancelled.append(handle)
        return UploadSessionStatus(state=self.state)


def _cp():
    return SimpleNamespace(
        stage="cancelling",
        session_protocol="stream",
        session_handle="upload-1",
        source_uri="s3://refs/genome.fa",
        reconcile_attempts=0,
        next_reconcile_at=None,
        reference="UPL-1",
        last_error_category="cancelled",
        cancel_from_stage="transferring",
    )


async def _settle(cp, adapter, monkeypatch):
    async def no_copies(cp, session):
        return None

    settled = []
    monkeypatch.setattr(upload_settlement, "_remove_owned_copies", no_copies)
    monkeypatch.setattr(upload_settlement, "_settled", lambda cp, stage, category: settled.append(stage))
    with patch("app.adapters.registry.get_storage_adapter", return_value=adapter):
        await upload_settlement._settle_received_cancellation(cp, None)
    return settled


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [UploadSessionState.UNKNOWN, UploadSessionState.ACTIVE])
async def test_settlement_keeps_the_session_and_retries_until_storage_confirms_it_ended(monkeypatch, state):
    cp = _cp()
    settled = await _settle(cp, _Adapter(state), monkeypatch)
    assert settled == []
    assert cp.stage == "cancelling" and cp.session_handle == "upload-1"
    assert cp.reconcile_attempts == 1 and cp.next_reconcile_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [UploadSessionState.ENDED, UploadSessionState.COMPLETED])
async def test_settlement_forgets_the_session_once_storage_confirms_it_ended(monkeypatch, state):
    cp = _cp()
    settled = await _settle(cp, _Adapter(state), monkeypatch)
    assert settled == ["cancelled"]
    assert cp.session_handle is None and cp.session_protocol is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "confirmed"),
    [
        (UploadSessionState.UNKNOWN, False),
        (UploadSessionState.ACTIVE, False),
        (UploadSessionState.ENDED, True),
        (UploadSessionState.COMPLETED, True),
    ],
)
async def test_the_import_retry_returns_only_once_storage_confirms_the_old_session_ended(state, confirmed):
    from app.services.reference_imports import AdapterImportStorage

    storage = AdapterImportStorage(_Adapter(state), asyncio.get_running_loop())
    if confirmed:
        await asyncio.to_thread(storage.abort_session, "s3://refs/genome.fa", "upload-1")
    else:
        with pytest.raises(ConnectionError):
            await asyncio.to_thread(storage.abort_session, "s3://refs/genome.fa", "upload-1")
