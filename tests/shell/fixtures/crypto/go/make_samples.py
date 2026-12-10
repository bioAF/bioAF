"""Write small synthetic Go executables' build info for the reader tests: ``python3 make_samples.py DIR``.

Each sample is a minimal ELF64 file carrying a Go build-info blob exactly as the Go linker lays it out: the
``\\xff Go buildinf:`` magic, pointer size, flags, then either the version and module info inline (flag 2, Go 1.18+)
or two pointers to Go string headers resolved through the ELF program headers (older layout, still read by Go).
"""

import struct
import sys
from pathlib import Path

MAGIC = b"\xff Go buildinf:"
SENTINEL_START = bytes.fromhex("3077af0c9274080241e1c107e6d618e6")
SENTINEL_END = bytes.fromhex("f932433186182072008242104116d8f2")
BASE = 0x400000


def uvarint(n: int) -> bytes:
    out = b""
    while n >= 0x80:
        out += bytes([n & 0x7F | 0x80])
        n >>= 7
    return out + bytes([n])


def modinfo(godebug: str | None) -> str:
    lines = ["path\tgithub.com/example/tool", "mod\tgithub.com/example/tool\t(devel)\t"]
    if godebug is not None:
        lines.append(f"build\tDefaultGODEBUG={godebug}")
    lines += ["build\tGOARCH=amd64", "build\tGOOS=linux"]
    return SENTINEL_START.decode("latin-1") + "\n".join(lines) + "\n" + SENTINEL_END.decode("latin-1")


def elf(body: bytes) -> bytes:
    """ELF64 header + one PT_LOAD segment mapping the whole file at BASE."""
    ehsize, phentsize = 64, 56
    total = ehsize + phentsize + len(body)
    header = b"\x7fELF" + bytes([2, 1, 1, 0]) + b"\0" * 8
    header += struct.pack("<HHIQQQIHHHHHH", 2, 62, 1, BASE, ehsize, 0, 0, ehsize, phentsize, 1, 0, 0, 0)
    phdr = struct.pack("<IIQQQQQQ", 1, 5, 0, BASE, BASE, total, total, 0x1000)
    return header + phdr + body


def inline(version: str, godebug: str | None) -> bytes:
    info = modinfo(godebug).encode("latin-1")
    blob = MAGIC + bytes([8, 2]) + b"\0" * 16 + uvarint(len(version)) + version.encode() + uvarint(len(info)) + info
    return elf(b"\0" * 64 + blob + b"\0" * 64)


def pointers(version: str, godebug: str | None) -> bytes:
    info = modinfo(godebug).encode("latin-1")
    prefix = 64 + 56 + 64  # ELF header, program header, padding
    blob_at = prefix
    headers_at = blob_at + 32
    data_at = headers_at + 32
    version_ptr, info_ptr = BASE + headers_at, BASE + headers_at + 16
    blob = MAGIC + bytes([8, 0]) + struct.pack("<QQ", version_ptr, info_ptr)
    blob = blob.ljust(32, b"\0")
    strings = struct.pack("<QQ", BASE + data_at, len(version)) + struct.pack(
        "<QQ", BASE + data_at + len(version), len(info)
    )
    return elf(b"\0" * 64 + blob + strings + version.encode() + info)


SAMPLES = {
    "go126": inline("go1.26.10", "winsymlink=0"),
    "go124_mlkem_off": inline("go1.24.3", "tlsmlkem=0"),
    "go123": inline("go1.23.10", None),
    "go123_kyber_off": inline("go1.23.10", "tlskyber=0"),
    "go121": inline("go1.21.13", None),
    "go121_pointers": pointers("go1.21.13", None),
    "go125_pointers": pointers("go1.25.1", None),
    "devel": inline("devel go1.27-abcdef", None),
}


if __name__ == "__main__":
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for name, data in SAMPLES.items():
        (out / name).write_bytes(data)
    (out / "not_elf").write_bytes(b"#!/bin/sh\necho hi\n")
    (out / "no_buildinfo").write_bytes(elf(b"\0" * 256))
    (out / "truncated").write_bytes(inline("go1.26.10", None)[:200])
