"""Which TLS key exchange a Go executable offers by default (dec-sec step 04e).

Terraform, its providers, Packer and its plugins are Go programs with Go's own TLS stack; the host's or the backend's
OpenSSL says nothing about them. Go embeds its toolchain version and the module's default GODEBUG settings in every
executable it links. This reads them, without running the binary, and classifies the Go default:

- ``hybrid_default``: Go 1.24 or later offers X25519MLKEM768, unless DefaultGODEBUG has ``tlsmlkem=0``.
- ``pre_standard_default``: Go 1.23 offers the pre-standard X25519Kyber768Draft00, unless ``tlskyber=0``.
- ``classical_default``: older Go, or the hybrid group switched off.
- ``unknown``: no readable build info, or a development toolchain.

This is capability evidence. A program can set its own preferences, and a GODEBUG environment variable at run time
overrides the default; observe the connection (crypto_diagnostics.py --observe-container) to measure it.

    python3 scripts/security/go_buildinfo.py FILE [FILE...]

Python 3.10+, standard library only. Exit status: 0 every file read; 1 one or more unreadable; 2 usage.
"""

from __future__ import annotations

import json
import mmap
import os
import re
import struct
import sys

MAGIC = b"\xff Go buildinf:"
SENTINEL = 16
MAX_STRING = 1 << 20
MAX_FILES = 64
_VERSION = re.compile(r"^go(\d+)\.(\d+)(?:\.\d+)?(?:[a-z]+\d*)?$")
_SAFE = re.compile(r"^[A-Za-z0-9 ._/=,+@:-]{0,512}$")


class BuildInfoError(Exception):
    """No readable Go build info; the argument is the sanitized reason."""


def _uvarint(data, offset: int) -> tuple[int, int]:
    value = shift = 0
    for _ in range(10):
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, offset
        shift += 7
    raise BuildInfoError("buildinfo_malformed")


def _segments(data) -> list[tuple[int, int, int]]:
    if data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        raise BuildInfoError("not_elf64_little_endian")
    phoff = struct.unpack_from("<Q", data, 0x20)[0]
    phentsize, phnum = struct.unpack_from("<HH", data, 0x36)
    segments = []
    for index in range(min(phnum, 64)):
        kind, _flags, offset, vaddr, _paddr, filesz = struct.unpack_from("<IIQQQQ", data, phoff + index * phentsize)
        if kind == 1:
            segments.append((vaddr, offset, filesz))
    return segments


def _at(data, segments, address: int, size: int) -> bytes:
    for vaddr, offset, filesz in segments:
        if vaddr <= address and address + size <= vaddr + filesz:
            start = offset + address - vaddr
            return bytes(data[start : start + size])
    raise BuildInfoError("buildinfo_pointer_unmapped")


def _go_string(data, segments, header: int) -> str:
    pointer, length = struct.unpack("<QQ", _at(data, segments, header, 16))
    if length > MAX_STRING:
        raise BuildInfoError("buildinfo_malformed")
    return _at(data, segments, pointer, length).decode("utf-8", "replace")


def read(data) -> tuple[str, str]:
    """(Go version, module info text) from an executable's bytes."""
    if data[:4] != b"\x7fELF":
        raise BuildInfoError("not_elf")
    at = data.find(MAGIC)
    if at < 0:
        raise BuildInfoError("no_go_buildinfo")
    if at + 32 > len(data):
        raise BuildInfoError("buildinfo_truncated")
    pointer_size, flags = data[at + 14], data[at + 15]
    try:
        if flags & 2:
            offset = at + 32
            length, offset = _uvarint(data, offset)
            version = bytes(data[offset : offset + length]).decode("utf-8", "replace")
            offset += length
            length, offset = _uvarint(data, offset)
            if length > MAX_STRING or offset + length > len(data):
                raise BuildInfoError("buildinfo_truncated")
            info = bytes(data[offset : offset + length]).decode("utf-8", "replace")
        else:
            if pointer_size != 8 or flags & 1:
                raise BuildInfoError("buildinfo_layout_unsupported")
            segments = _segments(data)
            version_header, info_header = struct.unpack_from("<QQ", data, at + 16)
            version = _go_string(data, segments, version_header)
            info = _go_string(data, segments, info_header)
    except (IndexError, struct.error):
        raise BuildInfoError("buildinfo_truncated") from None
    if len(info) >= 2 * SENTINEL:
        info = info[SENTINEL:-SENTINEL]
    return version, info


def classify(version: str, godebug: dict) -> str:
    match = _VERSION.match(version)
    if not match:
        return "unknown"
    minor = (int(match.group(1)), int(match.group(2)))
    if minor >= (1, 24):
        return "classical_default" if godebug.get("tlsmlkem") == "0" else "hybrid_default"
    if minor == (1, 23):
        return "classical_default" if godebug.get("tlskyber") == "0" else "pre_standard_default"
    return "classical_default"


def describe(path: str) -> dict:
    row = {
        "path": path,
        "go_version": None,
        "main_module": None,
        "default_godebug": None,
        "default_key_exchange": "unknown",
        "error": None,
    }
    try:
        with open(path, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            if size == 0:
                raise BuildInfoError("empty")
            with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
                version, info = read(data)
    except BuildInfoError as exc:
        row["error"] = str(exc)
        return row
    except OSError:
        row["error"] = "unreadable"
        return row
    godebug_text = ""
    for line in info.splitlines():
        parts = line.split("\t")
        if parts[0] == "path" and len(parts) > 1:
            row["main_module"] = parts[1] if _SAFE.match(parts[1]) else None
        elif parts[0] == "build" and len(parts) > 1 and parts[1].startswith("DefaultGODEBUG="):
            godebug_text = parts[1].split("=", 1)[1]
    godebug = dict(item.split("=", 1) for item in godebug_text.split(",") if "=" in item)
    row["go_version"] = version if _SAFE.match(version) else None
    row["default_godebug"] = godebug_text if godebug_text and _SAFE.match(godebug_text) else None
    row["default_key_exchange"] = classify(version, godebug)
    return row


def main(argv: list[str]) -> int:
    if not argv or len(argv) > MAX_FILES or any(a.startswith("-") for a in argv):
        print("go_buildinfo: usage: go_buildinfo.py FILE [FILE...]", file=sys.stderr)
        return 2
    rows = [describe(path) for path in argv]
    print(json.dumps({"schema": "bioaf-go-buildinfo/1", "binaries": rows}, indent=2, sort_keys=True))
    return 1 if any(r["error"] for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
