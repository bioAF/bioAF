"""Bounded reads and create-only saves of retained diagnostic text through any storage adapter.

One reader for every retained diagnostic (the head pod's saved log, the Nextflow report and trace,
and Custom Pipeline reports and logs) so each read is bounded the same way and tells its caller
what it actually found. The callers keep their existing responses; the outcome stays internal.

- ``read_retained_text`` makes one ``read_current`` call with a byte bound, never an existence
  check followed by a separate download. An object over the bound returns nothing, never a prefix.
- ``save_retained_text`` publishes create-only (``write_bytes_create_only``): it never replaces an
  object. When the destination is occupied or the reply was lost it reads the destination back and
  compares the exact bytes: the same bytes are the same save, different bytes are a conflict and
  are left untouched.

Provider errors never leave here as text: callers get an outcome, and the server log gets the
error class only (a provider message can carry a signed URL or a credential).
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from enum import Enum

from app.adapters.models import (
    DestinationExists,
    ObjectTooLarge,
    StorageAccessDenied,
    StorageObjectNotFound,
)

logger = logging.getLogger("bioaf.adapters.storage.retained_text")

# No cutoff until real GCP sizes are measured (owner decision, 2026-12-14): a retained artifact is
# read whole, as GCP always read it, so nothing the run page showed before is hidden. Callers may
# still pass a smaller ``max_bytes``; a bounded read never returns part of an object. Bounding these
# reads is a stage 6 measurement followed by an owner decision.
DIAGNOSTIC_MAX_BYTES = sys.maxsize - 1

_SCHEMES = ("gs://", "s3://")


class RetainedOutcome(str, Enum):
    FOUND = "found"
    EMPTY = "empty"
    ABSENT = "absent"
    DENIED = "denied"
    UNAVAILABLE = "unavailable"
    OVER_LIMIT = "over_limit"
    MALFORMED = "malformed"


@dataclass(frozen=True)
class RetainedText:
    outcome: RetainedOutcome
    text: str | None = None
    size: int | None = None
    # The object's custom metadata, from the same version as the text (``read_retained_object``).
    metadata: dict[str, str] | None = None

    @property
    def usable(self) -> bool:
        """Text a caller may show or parse (an empty object is usable, and empty)."""
        return self.outcome in (RetainedOutcome.FOUND, RetainedOutcome.EMPTY)


class SaveOutcome(str, Enum):
    SAVED = "saved"
    ALREADY_SAVED = "already_saved"
    CONFLICT = "conflict"
    NOTHING_TO_SAVE = "nothing_to_save"
    UNCONFIRMED = "unconfirmed"

    @property
    def retained(self) -> bool:
        """The intended bytes are at the destination."""
        return self in (SaveOutcome.SAVED, SaveOutcome.ALREADY_SAVED)


def _object_uri(uri: str | None) -> bool:
    return isinstance(uri, str) and uri.startswith(_SCHEMES) and len(uri) > 5


async def _read_bytes(storage, uri: str, max_bytes: int) -> tuple[RetainedOutcome, bytes | None]:
    try:
        current = await storage.read_current(uri, max_bytes=max_bytes)
    except StorageObjectNotFound:
        return RetainedOutcome.ABSENT, None
    except StorageAccessDenied:
        logger.warning("Retained diagnostic read refused by storage (outcome=denied)")
        return RetainedOutcome.DENIED, None
    except ObjectTooLarge:
        logger.warning("Retained diagnostic larger than %d bytes was not read (outcome=over_limit)", max_bytes)
        return RetainedOutcome.OVER_LIMIT, None
    except Exception as exc:
        logger.warning("Retained diagnostic read failed (outcome=unavailable, error_type=%s)", type(exc).__name__)
        return RetainedOutcome.UNAVAILABLE, None
    data = current.data
    if len(data) > max_bytes:  # a short or long read is never trusted as complete
        return RetainedOutcome.OVER_LIMIT, None
    return (RetainedOutcome.EMPTY if not data else RetainedOutcome.FOUND), data


async def read_retained_text(
    storage, uri: str | None, *, max_bytes: int = DIAGNOSTIC_MAX_BYTES, strict: bool = False
) -> RetainedText:
    """Read one retained object as text, within ``max_bytes``.

    ``strict`` refuses bytes that are not UTF-8 (``MALFORMED``), for input that is parsed. Otherwise
    undecodable bytes are replaced, as the live pod log is, so a log stays readable.
    """
    if not _object_uri(uri):
        return RetainedText(RetainedOutcome.UNAVAILABLE)
    outcome, data = await _read_bytes(storage, uri, max_bytes)
    if data is None:
        return RetainedText(outcome)
    try:
        text = data.decode("utf-8", errors="strict" if strict else "replace")
    except UnicodeDecodeError:
        return RetainedText(RetainedOutcome.MALFORMED, size=len(data))
    return RetainedText(outcome, text=text, size=len(data))


async def read_retained_version(storage, identity, *, strict: bool = False) -> RetainedText:
    """Exactly the recorded version ``identity`` names, as text, with the shared outcomes.

    A replaced version (``ObjectChanged``) is unavailable, never another version's bytes.
    """
    from app.adapters.models import ObjectChanged

    if identity is None or not _object_uri(getattr(identity, "uri", None)):
        return RetainedText(RetainedOutcome.UNAVAILABLE)
    try:
        data = await storage.read_version(identity, max_bytes=DIAGNOSTIC_MAX_BYTES)
    except StorageObjectNotFound:
        return RetainedText(RetainedOutcome.ABSENT)
    except StorageAccessDenied:
        logger.warning("Retained diagnostic read refused by storage (outcome=denied)")
        return RetainedText(RetainedOutcome.DENIED)
    except ObjectChanged:
        logger.warning("Recorded diagnostic version is no longer readable (outcome=unavailable)")
        return RetainedText(RetainedOutcome.UNAVAILABLE)
    except (ObjectTooLarge, ValueError):
        logger.warning("Retained diagnostic version was not read (outcome=over_limit)")
        return RetainedText(RetainedOutcome.OVER_LIMIT)
    except Exception as exc:
        logger.warning("Retained diagnostic read failed (outcome=unavailable, error_type=%s)", type(exc).__name__)
        return RetainedText(RetainedOutcome.UNAVAILABLE)
    try:
        text = data.decode("utf-8", errors="strict" if strict else "replace")
    except UnicodeDecodeError:
        return RetainedText(RetainedOutcome.MALFORMED, size=len(data))
    outcome = RetainedOutcome.EMPTY if not data else RetainedOutcome.FOUND
    return RetainedText(outcome, text=text, size=len(data))


async def _read_object(
    storage, uri: str, max_bytes: int
) -> tuple[RetainedOutcome, bytes | None, dict[str, str] | None]:
    """One exact version's bytes and custom metadata (``inspect_object`` then ``read_version``)."""
    from app.adapters.models import ObjectChanged

    try:
        observed = await storage.inspect_object(uri)
        data = await storage.read_version(observed.identity, max_bytes=max_bytes)
    except StorageObjectNotFound:
        return RetainedOutcome.ABSENT, None, None
    except StorageAccessDenied:
        logger.warning("Retained diagnostic read refused by storage (outcome=denied)")
        return RetainedOutcome.DENIED, None, None
    except (ObjectTooLarge, ValueError):
        logger.warning("Retained diagnostic larger than %d bytes was not read (outcome=over_limit)", max_bytes)
        return RetainedOutcome.OVER_LIMIT, None, None
    except ObjectChanged:
        logger.warning("Retained diagnostic changed while it was read (outcome=unavailable)")
        return RetainedOutcome.UNAVAILABLE, None, None
    except Exception as exc:
        logger.warning("Retained diagnostic read failed (outcome=unavailable, error_type=%s)", type(exc).__name__)
        return RetainedOutcome.UNAVAILABLE, None, None
    outcome = RetainedOutcome.EMPTY if not data else RetainedOutcome.FOUND
    return outcome, data, dict(observed.metadata or {})


async def read_retained_object(
    storage, uri: str | None, *, max_bytes: int = DIAGNOSTIC_MAX_BYTES, strict: bool = False
) -> RetainedText:
    """``read_retained_text`` plus the object's custom metadata, both from one exact version.

    The metadata and the version are read together (``inspect_object``); the bytes of exactly that
    version follow (``read_version``), so the text is never another version's than the metadata.
    """
    if not _object_uri(uri):
        return RetainedText(RetainedOutcome.UNAVAILABLE)
    outcome, data, metadata = await _read_object(storage, uri, max_bytes)
    if data is None:
        return RetainedText(outcome)
    try:
        text = data.decode("utf-8", errors="strict" if strict else "replace")
    except UnicodeDecodeError:
        return RetainedText(RetainedOutcome.MALFORMED, size=len(data), metadata=metadata)
    return RetainedText(outcome, text=text, size=len(data), metadata=metadata)


async def save_retained_text(
    storage,
    uri: str,
    data: bytes,
    *,
    metadata: dict[str, str] | None = None,
    max_bytes: int = DIAGNOSTIC_MAX_BYTES,
) -> SaveOutcome:
    """Publish ``data`` (and ``metadata``) at ``uri`` create-only as ``text/plain``; reconcile an
    occupied destination.

    The destination is the same save only when it holds exactly these bytes and this metadata; any
    other object is a conflict and is left untouched. Retried nowhere here: an unconfirmed save is
    reported, and the caller's existing owner decides whether a later pass may try again.
    """
    if not data:
        return SaveOutcome.NOTHING_TO_SAVE
    try:
        if metadata:
            await storage.write_bytes_create_only(uri, data, content_type="text/plain", metadata=metadata)
        else:
            await storage.write_bytes_create_only(uri, data, content_type="text/plain")
        return SaveOutcome.SAVED
    except DestinationExists:
        pass
    except Exception as exc:
        # The write may or may not have applied (a lost reply): only the destination can say.
        logger.warning("Retained diagnostic save did not confirm (error_type=%s); reading it back", type(exc).__name__)
    if metadata:
        outcome, existing, existing_metadata = await _read_object(storage, uri, max(max_bytes, len(data)))
        same = existing is not None and existing == data and existing_metadata == metadata
    else:
        outcome, existing = await _read_bytes(storage, uri, max(max_bytes, len(data)))
        same = existing is not None and existing == data
    if same:
        return SaveOutcome.ALREADY_SAVED
    if outcome in (RetainedOutcome.FOUND, RetainedOutcome.EMPTY, RetainedOutcome.OVER_LIMIT):
        logger.warning("Retained diagnostic destination holds a different object; it was left untouched")
        return SaveOutcome.CONFLICT
    return SaveOutcome.UNCONFIRMED
