"""Executable evidence (scripts/executable_evidence.py): what a pinned Go binary is really built from.

Terraform and Packer are Go programs whose standard library and modules are linked into the executable; the
backend image ships no Go toolchain, and an OS refresh does not replace them. The reviewed evidence file records the
Go release and every module the released binary embeds, read from the binary's own build information, plus each
vulnerability-scan finding and its disposition. ``verify`` reads the packaged executable again and fails if its hash
or build information differs from the evidence, or if a scan reports an advisory the evidence does not acknowledge.
A version string typed into the inventory is not evidence.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "executable_evidence.py"


@pytest.fixture(scope="module")
def evidence():
    spec = importlib.util.spec_from_file_location("executable_evidence", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _uvarint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


SENTINEL_START = bytes.fromhex("3077af0c9274080241e1c107e6d618e6")
SENTINEL_END = bytes.fromhex("f932433186182072008242104116d8f2")
MODINFO = (
    "path\tgithub.com/hashicorp/terraform\n"
    "mod\tgithub.com/hashicorp/terraform\t(devel)\t\n"
    "dep\tgolang.org/x/crypto\tv0.58.0\th1:abc=\n"
    "dep\tgo.opentelemetry.io/otel\tv1.45.0\th1:def=\n"
    "dep\tgithub.com/example/old\tv1.0.0\th1:ghi=\n"
    "=>\tgithub.com/example/fork\tv1.0.1\th1:jkl=\n"
    "build\tCGO_ENABLED=0\n"
    "build\tGOARCH=amd64\n"
    "build\tGOOS=linux\n"
)


def _binary(tmp_path: Path, go="go1.26.10", modinfo=MODINFO, name="terraform") -> Path:
    header = b"\xff Go buildinf:" + bytes([8, 0x02])
    header += b"\x00" * (32 - len(header))
    mod = SENTINEL_START + modinfo.encode() + SENTINEL_END
    body = header + _uvarint(len(go)) + go.encode() + _uvarint(len(mod)) + mod
    # Some leading bytes so the reader has to find the aligned header, as in a real ELF.
    path = tmp_path / name
    path.write_bytes(b"\x7fELF" + b"\x00" * 60 + body + b"\x00" * 64)
    return path


def test_build_info_is_read_from_the_binary_itself(evidence, tmp_path):
    info = evidence.read_build_info(_binary(tmp_path).read_bytes())

    assert info["go_version"] == "go1.26.10"
    assert info["path"] == "github.com/hashicorp/terraform"
    assert info["modules"]["golang.org/x/crypto"] == "v0.58.0"
    assert info["modules"]["go.opentelemetry.io/otel"] == "v1.45.0"
    # A replaced module is recorded as what was actually linked.
    assert info["modules"]["github.com/example/old"] == "github.com/example/fork@v1.0.1"
    assert info["build"]["GOARCH"] == "amd64" and info["build"]["CGO_ENABLED"] == "0"


def test_a_file_without_go_build_info_is_refused(evidence, tmp_path):
    path = tmp_path / "not-go"
    path.write_bytes(b"\x7fELF" + b"\x00" * 1024)
    with pytest.raises(ValueError, match="build information"):
        evidence.read_build_info(path.read_bytes())


def test_record_then_verify_the_same_binary(evidence, tmp_path):
    binary = _binary(tmp_path)
    scan = [{"osv": "GO-2026-6859", "disposition": "unresolved", "evidence": "net/http server only"}]
    record = evidence.record("terraform", "1.17.2", binary, zip_sha256="e" * 64, acknowledged=scan)

    assert record["binary_sha256"] == hashlib.sha256(binary.read_bytes()).hexdigest()
    assert record["go_version"] == "go1.26.10" and record["zip_sha256"] == "e" * 64
    assert evidence.verify(record, binary) == []


def test_a_different_binary_fails_verification(evidence, tmp_path):
    record = evidence.record("terraform", "1.17.2", _binary(tmp_path), zip_sha256="e" * 64)
    other = _binary(tmp_path, go="go1.26.11", name="other")

    problems = evidence.verify(record, other)

    assert any("sha256" in p for p in problems)
    assert any("go1.26.11" in p for p in problems)


def test_a_changed_embedded_module_fails_verification(evidence, tmp_path):
    record = evidence.record("terraform", "1.17.2", _binary(tmp_path), zip_sha256="e" * 64)
    changed = _binary(tmp_path, modinfo=MODINFO.replace("v0.58.0", "v0.57.0"), name="changed")
    record["binary_sha256"] = hashlib.sha256(changed.read_bytes()).hexdigest()  # isolate the module check

    assert any("golang.org/x/crypto" in p for p in evidence.verify(record, changed))


def _govulncheck_stream(*ids: str) -> str:
    lines = [json.dumps({"config": {"scanner_version": "v1.10.0", "db_last_modified": "2026-11-24T15:56:00Z"}})]
    for osv in ids:
        lines.append(json.dumps({"osv": {"id": osv, "aliases": [], "summary": "x"}}))
        lines.append(json.dumps({"finding": {"osv": osv, "trace": [{"module": "stdlib", "package": "net/http"}]}}))
    return "\n".join(lines)


def test_a_scan_finding_the_evidence_acknowledges_passes(evidence, tmp_path):
    record = evidence.record(
        "terraform",
        "1.17.2",
        _binary(tmp_path),
        zip_sha256="e" * 64,
        acknowledged=[{"osv": "GO-2026-6859", "disposition": "unresolved", "evidence": "server only"}],
    )
    assert evidence.unacknowledged(record, _govulncheck_stream("GO-2026-6859")) == []


def test_a_new_scan_finding_is_reported(evidence, tmp_path):
    record = evidence.record("terraform", "1.17.2", _binary(tmp_path), zip_sha256="e" * 64)
    assert evidence.unacknowledged(record, _govulncheck_stream("GO-2027-0001")) == ["GO-2027-0001"]


def test_every_acknowledged_finding_has_a_disposition_and_evidence(evidence, tmp_path):
    with pytest.raises(ValueError, match="disposition"):
        evidence.record(
            "terraform", "1.17.2", _binary(tmp_path), zip_sha256="e" * 64, acknowledged=[{"osv": "GO-2026-6859"}]
        )
    with pytest.raises(ValueError, match="disposition"):
        evidence.record(
            "terraform",
            "1.17.2",
            _binary(tmp_path),
            zip_sha256="e" * 64,
            acknowledged=[{"osv": "GO-2026-6859", "disposition": "fixed", "evidence": "x"}],
        )
