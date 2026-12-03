"""Pinned Go executables: the image, CI and inventory agree on one reviewed release, backed by binary evidence.

A Terraform or Packer download is recorded in docker/image-inputs.json with its archive hash, the Go release the
binary was built with and a pointer to docker/executable-evidence/<name>.json, which was read from the released
binary itself (scripts/executable_evidence.py). Every consumer must fetch exactly that release, and the evidence must
describe exactly that archive. The Build workflow verifies the packaged binary against the same evidence.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MANIFEST = json.loads((REPO / "docker" / "image-inputs.json").read_text())
EXECUTABLES = [
    d
    for d in MANIFEST["downloads"]
    if d["name"] in ("terraform", "packer", "packer-plugin-googlecompute", "packer-plugin-amazon")
]


def _download(name: str) -> dict:
    return next(d for d in MANIFEST["downloads"] if d["name"] == name)


def _evidence(entry: dict) -> dict:
    return json.loads((REPO / entry["evidence"]).read_text())


@pytest.mark.parametrize("entry", EXECUTABLES, ids=lambda e: e["name"])
def test_each_go_executable_records_its_release_go_build_and_evidence(entry):
    for field in ("version", "sha256", "binary_sha256", "go_version", "evidence"):
        assert entry.get(field), f"{entry['name']}: {field} missing"
    assert f"/{entry['version']}/" in entry["url"] and f"_{entry['version']}_linux_amd64.zip" in entry["url"]
    evidence = _evidence(entry)
    assert evidence["name"] == entry["name"] and evidence["version"] == entry["version"]
    # ``sha256`` is what the consumer checks: the archive, or for a plugin ``packer init`` installs, the binary.
    assert evidence["zip_sha256"] == entry.get("archive_sha256", entry["sha256"])
    assert evidence["binary_sha256"] == entry["binary_sha256"]
    assert evidence["go_version"] == entry["go_version"]
    assert evidence["build"].get("GOARCH") == "amd64" and evidence["build"].get("GOOS") == "linux"
    assert evidence["modules"], "the evidence lists the modules linked into the binary"


@pytest.mark.parametrize("entry", EXECUTABLES, ids=lambda e: e["name"])
def test_a_release_with_residual_findings_is_labeled_interim(entry):
    findings = _evidence(entry)["acknowledged_findings"]
    for finding in findings:
        assert finding["osv"] and finding["disposition"] and finding["evidence"]
    unresolved = [f["osv"] for f in findings if f["disposition"] == "unresolved"]
    if unresolved:
        assert entry["status"] == "interim", f"{entry['name']} has unresolved findings {unresolved}"
        assert all(osv in entry["status_reason"] for osv in unresolved)
    else:
        assert entry["status"] == "pinned"


def test_the_backend_image_fetches_the_recorded_terraform_release():
    entry = _download("terraform")
    dockerfile = (REPO / "docker" / "Dockerfile.backend").read_text()
    assert f"ARG TERRAFORM_SHA256={entry['sha256']}" in dockerfile
    versions = set(re.findall(r"terraform[/_](\d+\.\d+\.\d+)", dockerfile))
    assert versions == {entry["version"]}, f"Dockerfile.backend names Terraform {sorted(versions)}"


def test_the_backend_image_ships_terraforms_license_beside_the_binary():
    # Terraform 1.6+ is under the Business Source License 1.1, which requires the license to be conspicuously
    # displayed on each copy. HashiCorp's release zip carries it as LICENSE.txt; the image must keep it.
    dockerfile = (REPO / "docker" / "Dockerfile.backend").read_text()
    unzip = re.search(r'unzip "\$zip" ([^\n\\]+?)\s+-d /out', dockerfile)
    assert unzip, "Dockerfile.backend no longer extracts Terraform with unzip into /out"
    assert set(unzip.group(1).split()) == {"terraform", "LICENSE.txt"}
    copies = re.findall(r"^COPY --from=terraform (\S+) (\S+)$", dockerfile, re.MULTILINE)
    assert ("/out/terraform", "/usr/local/bin/terraform") in copies
    assert ("/out/LICENSE.txt", "/usr/local/share/doc/terraform/LICENSE.txt") in copies


def test_ci_validates_with_the_same_terraform_release():
    entry = _download("terraform")
    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text()
    assert re.findall(r'terraform_version:\s*"([^"]+)"', ci) == [entry["version"]]


def test_the_dependency_guide_names_the_recorded_terraform_release():
    entry = _download("terraform")
    guide = (REPO / "docker" / "DEPENDENCIES.md").read_text()
    assert f"Terraform {entry['version']}" in guide
