#!/usr/bin/env python3
"""Evidence for pinned Go executables: what the released binary is built from, and which scan findings remain.

Terraform and Packer link the Go standard library and their modules into one executable. Refreshing the OS or a
Go package in the image does not change them, and the image carries no Go toolchain. So the reviewed evidence for
each pinned executable lives in ``docker/executable-evidence/<name>.json``: the release version, the archive and
extracted binary hashes, and the Go release and module versions read from the binary's own build information.
Every advisory a binary-mode vulnerability scan still reports is listed there too, with a disposition and its
evidence.

    record <name> <version> <binary> --zip-sha256 H [--acknowledge FILE] [--output FILE]
        Write the evidence for a reviewed binary (``--acknowledge``: a JSON list of acknowledged findings).
    verify <evidence.json> <binary> [--govulncheck SCAN.json]
        Exit 1 if the binary's hash or build information differs from the evidence, or if the scan reports an
        advisory the evidence does not acknowledge.

Reading build information needs no Go toolchain: it is parsed from the ``\\xff Go buildinf:`` record that every
Go 1.18+ executable carries (the format ``go version -m`` reads).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

MAGIC = b"\xff Go buildinf:"
# Dispositions a still-reported finding may carry. "fixed" is not one: a fixed advisory is no longer reported.
ACKNOWLEDGED_DISPOSITIONS = (
    "not affected with evidence",
    "unresolved",
    "out of core scope with follow-up",
)


def _uvarint(data: bytes, offset: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if offset >= len(data):
            raise ValueError("Truncated Go build information")
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7
        if shift > 63:
            raise ValueError("Malformed Go build information")


def read_build_info(data: bytes) -> dict:
    """The Go release, main path, linked modules and build settings recorded in a Go executable."""
    offset = data.find(MAGIC)
    while offset != -1 and offset % 16:
        offset = data.find(MAGIC, offset + 1)
    if offset == -1:
        raise ValueError("No Go build information found in this file")
    flags = data[offset + 15]
    if not flags & 0x02:
        raise ValueError(
            "Go build information predates Go 1.18 (no inline strings); not supported"
        )
    cursor = offset + 32
    length, cursor = _uvarint(data, cursor)
    go_version = data[cursor : cursor + length].decode()
    cursor += length
    length, cursor = _uvarint(data, cursor)
    modinfo = data[cursor : cursor + length]
    if len(modinfo) >= 33 and modinfo[-17:-16] == b"\n":
        modinfo = modinfo[16:-16]
    info: dict = {
        "go_version": go_version,
        "path": None,
        "main": None,
        "modules": {},
        "build": {},
    }
    last_dep = None
    for line in modinfo.decode().splitlines():
        fields = line.split("\t")
        kind = fields[0]
        if kind == "path" and len(fields) > 1:
            info["path"] = fields[1]
        elif kind == "mod" and len(fields) > 2:
            info["main"] = f"{fields[1]}@{fields[2]}"
        elif kind == "dep" and len(fields) > 2:
            info["modules"][fields[1]] = fields[2]
            last_dep = fields[1]
        elif kind == "=>" and len(fields) > 2 and last_dep:
            info["modules"][last_dep] = f"{fields[1]}@{fields[2]}"
        elif kind == "build" and len(fields) > 1 and "=" in fields[1]:
            key, _, value = fields[1].partition("=")
            info["build"][key] = value
    if not go_version.startswith("go"):
        raise ValueError("No Go build information found in this file")
    return info


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_acknowledged(acknowledged: list[dict]) -> list[dict]:
    for item in acknowledged:
        if (
            not item.get("osv")
            or item.get("disposition") not in ACKNOWLEDGED_DISPOSITIONS
            or not item.get("evidence")
        ):
            raise ValueError(
                f"Acknowledged finding {item.get('osv')!r} needs an osv id, evidence and a disposition from "
                f"{ACKNOWLEDGED_DISPOSITIONS}"
            )
    return acknowledged


def record(
    name: str,
    version: str,
    binary: Path,
    *,
    zip_sha256: str,
    acknowledged: list[dict] | None = None,
) -> dict:
    """The evidence for a reviewed binary."""
    info = read_build_info(Path(binary).read_bytes())
    return {
        "name": name,
        "version": version,
        "zip_sha256": zip_sha256,
        "binary_sha256": _sha256(Path(binary)),
        "go_version": info["go_version"],
        "path": info["path"],
        "build": info["build"],
        "modules": dict(sorted(info["modules"].items())),
        "acknowledged_findings": _check_acknowledged(list(acknowledged or [])),
    }


def verify(evidence: dict, binary: Path) -> list[str]:
    """Differences between the evidence and the binary in front of us (empty when they agree)."""
    problems = []
    actual_sha = _sha256(Path(binary))
    if actual_sha != evidence["binary_sha256"]:
        problems.append(
            f"binary sha256 is {actual_sha}, evidence records {evidence['binary_sha256']}"
        )
    try:
        info = read_build_info(Path(binary).read_bytes())
    except ValueError as exc:
        return [*problems, str(exc)]
    if info["go_version"] != evidence["go_version"]:
        problems.append(
            f"built with {info['go_version']}, evidence records {evidence['go_version']}"
        )
    recorded = evidence.get("modules") or {}
    for module in sorted(set(recorded) | set(info["modules"])):
        if recorded.get(module) != info["modules"].get(module):
            problems.append(
                f"module {module} is {info['modules'].get(module)}, evidence records {recorded.get(module)}"
            )
    return problems


def _scan_ids(stream: str) -> set[str]:
    decoder = json.JSONDecoder()
    found: set[str] = set()
    i = 0
    while i < len(stream):
        while i < len(stream) and stream[i].isspace():
            i += 1
        if i >= len(stream):
            break
        obj, i = decoder.raw_decode(stream, i)
        if "finding" in obj:
            found.add(obj["finding"]["osv"])
    return found


def unacknowledged(evidence: dict, govulncheck_json: str) -> list[str]:
    """Advisories a ``govulncheck -mode=binary -format json`` scan reports that the evidence does not acknowledge."""
    acknowledged = {item["osv"] for item in evidence.get("acknowledged_findings") or []}
    return sorted(_scan_ids(govulncheck_json) - acknowledged)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("record")
    r.add_argument("name")
    r.add_argument("version")
    r.add_argument("binary", type=Path)
    r.add_argument("--zip-sha256", required=True)
    r.add_argument("--acknowledge", type=Path)
    r.add_argument("--output", type=Path)
    v = sub.add_parser("verify")
    v.add_argument("evidence", type=Path)
    v.add_argument("binary", type=Path)
    v.add_argument("--govulncheck", type=Path)
    args = parser.parse_args(argv)

    if args.command == "record":
        acknowledged = (
            json.loads(args.acknowledge.read_text()) if args.acknowledge else []
        )
        result = record(
            args.name,
            args.version,
            args.binary,
            zip_sha256=args.zip_sha256,
            acknowledged=acknowledged,
        )
        text = json.dumps(result, indent=1) + "\n"
        if args.output:
            args.output.write_text(text)
        else:
            sys.stdout.write(text)
        return 0

    evidence = json.loads(args.evidence.read_text())
    problems = verify(evidence, args.binary)
    if args.govulncheck:
        for osv in unacknowledged(evidence, args.govulncheck.read_text()):
            problems.append(
                f"scan reports {osv}, which {args.evidence} does not acknowledge"
            )
    for problem in problems:
        print(f"{evidence['name']}: {problem}", file=sys.stderr)
    if not problems:
        print(
            f"{evidence['name']} {evidence['version']}: binary, {evidence['go_version']} and modules match the evidence"
        )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
