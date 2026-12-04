"""The one path policy for names that become Reference Dataset object keys.

Every source of a name passes these rules before any key is built: browser file names, names
derived from a URL, recovery entries found in storage, expected-file manifests, and archive members.

- A name is a relative path of one or more segments joined by ``/``. Safe subdirectories are kept
  (``index/star/SA``); each segment is at most 255 bytes and the path at most 500 characters.
- Refused: an empty name, a leading ``/``, empty, ``.`` or ``..`` segments, a backslash, control
  characters, and percent-encoded aliases of ``/``, ``\\``, ``.`` or ``..`` (``%2e%2e``, ``%2f``).
- Names are kept in one Unicode form (NFC), so two spellings of one name are one name.
- Within one dataset a name may appear once, compared after NFC and case folding: object stores are
  case-sensitive, but the filesystems pipelines stage references onto may not be.
- Archive members: regular files only. A directory entry carries no bytes and is skipped; links,
  devices and FIFOs are refused, never followed. A leading ``./`` (``tar -C dir .``) is dropped.
"""

from __future__ import annotations

import re
import tarfile
import unicodedata
from urllib.parse import unquote

from app.exceptions import ValidationError

_SEGMENT_MAX_BYTES = 255
# ReferenceDatasetFile.filename is VARCHAR(500).
_PATH_MAX_CHARS = 500
_ENCODED = re.compile(r"%[0-9A-Fa-f]{2}")


def _refuse(name: str, why: str) -> ValidationError:
    shown = name if len(name) <= 120 else name[:117] + "..."
    return ValidationError(f"The file name {shown!r} is not allowed: {why}.")


def reference_path(name: object) -> str:
    """``name`` as a safe relative path within a dataset (NFC), or ValidationError."""
    if not isinstance(name, str) or not name:
        raise ValidationError("A file name is required.")
    if any(unicodedata.category(c) == "Cc" for c in name):
        raise _refuse(name, "it contains control characters")
    if "\\" in name:
        raise _refuse(name, "it contains a backslash")
    name = unicodedata.normalize("NFC", name)
    if name.startswith("/"):
        raise _refuse(name, "it is an absolute path")
    if len(name) > _PATH_MAX_CHARS:
        raise _refuse(name, f"it is longer than {_PATH_MAX_CHARS} characters")
    for segment in name.split("/"):
        if segment in ("", ".", ".."):
            raise _refuse(name, "it has an empty, '.' or '..' path segment")
        if _ENCODED.search(segment):
            decoded = unquote(segment)
            if decoded in (".", "..") or "/" in decoded or "\\" in decoded:
                raise _refuse(name, "it encodes a path separator or traversal")
        if len(segment.encode("utf-8")) > _SEGMENT_MAX_BYTES:
            raise _refuse(name, f"a path segment is longer than {_SEGMENT_MAX_BYTES} bytes")
    return name


def collision_key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


class ReferencePathSet:
    """The names already accepted for one dataset operation; a repeat (after NFC and case folding)
    is refused. The durable rule is the database's one checkpoint per (operation, file)."""

    def __init__(self) -> None:
        self._keys: dict[str, str] = {}

    def add(self, name: object) -> str:
        path = reference_path(name)
        key = collision_key(path)
        if key in self._keys:
            raise ValidationError(f"The file name {path!r} appears more than once in this reference dataset.")
        self._keys[key] = path
        return path

    def __contains__(self, name: str) -> bool:
        return collision_key(name) in self._keys


def archive_member_path(member: tarfile.TarInfo) -> str | None:
    """The dataset path for a regular archive member, None for a directory, else ValidationError."""
    if member.isdir():
        return None
    name = member.name
    if not (member.isfile()):
        kind = "a link" if (member.issym() or member.islnk()) else "a special entry"
        raise _refuse(name, f"the archive entry is {kind}")
    if name.endswith("/"):
        return None
    while name.startswith("./"):
        name = name[2:]
    return reference_path(name)
