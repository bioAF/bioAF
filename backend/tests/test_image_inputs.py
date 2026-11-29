"""Every external image and download bioAF builds from is pinned, recorded and used exactly as recorded.

docker/image-inputs.json is the inventory (docker/DEPENDENCIES.md). These tests read the real consumers (Dockerfiles,
Compose, CI workflows, embedded build templates and staging adapters) and prove three things: every external image
they pull is digest-pinned; each pinned reference is the one the inventory records for that consumer; and no consumer
keeps a second, unpinned spelling of a recorded repository. A refresh therefore has to move the inventory and every
consumer together, including recipes generated from Python strings that Dependabot cannot see.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MANIFEST = json.loads((REPO / "docker" / "image-inputs.json").read_text())
IMAGES = MANIFEST["images"]
DOWNLOADS = MANIFEST["downloads"]

DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
# Files whose image references are checked line by line, beyond the consumers the inventory names.
SCANNED = sorted(
    {consumer for entry in IMAGES for consumer in entry["consumers"]}
    | {
        "docker/Dockerfile.backend",
        "docker/Dockerfile.frontend",
        "docker/Dockerfile.cellxgene",
        "docker/Dockerfile.bioaf-scrna",
        "docker/docker-compose.yml",
        "docker/docker-compose.dev.yml",
        ".github/workflows/ci.yml",
        ".github/workflows/build.yml",
        ".github/workflows/release.yml",
        ".github/workflows/backend-benchmark.yml",
    }
)
# bioAF's own published images are release outputs, selected by the release tag, not external inputs.
OWN_IMAGES = re.compile(r"^ghcr\.io/bioaf/")
PLACEHOLDER = re.compile(r"[{}$]|__[A-Z_]+__")


def _code_lines(path: Path) -> list[str]:
    return [line for line in path.read_text().splitlines() if not line.lstrip().startswith("#")]


def _references(rel: str) -> list[str]:
    """The external image references a consumer pulls: FROM / COPY --from in recipes, image: in YAML."""
    lines = _code_lines(REPO / rel)
    stages: set[str] = set()
    refs: list[str] = []
    for line in lines:
        stage = re.match(r"\s*FROM\s+\S+\s+AS\s+(\S+)", line)
        if stage:
            stages.add(stage.group(1).lower())
    for line in lines:
        for pattern in (r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)", r"COPY\s+--from=(\S+)", r"^\s*-?\s*image:\s*(\S+)"):
            # Recipe keywords are upper case, which also keeps Python's ``from x import`` out.
            for match in re.finditer(pattern, line):
                ref = match.group(1).strip("\"'")
                if ref.lower() in stages or PLACEHOLDER.search(ref) or OWN_IMAGES.match(ref):
                    continue
                refs.append(ref)
    return refs


def _repository(reference: str) -> str:
    name = reference.split("@", 1)[0]
    last = name.rsplit("/", 1)[-1]
    return name.rsplit(":", 1)[0] if ":" in last else name


def test_every_inventory_entry_records_what_a_review_needs():
    for entry in IMAGES:
        for field in ("name", "reference", "amd64_digest", "source_owner", "version", "kind", "consumers"):
            assert entry.get(field), f"{entry.get('name')}: {field} missing"
        assert entry["support_horizon"], entry["name"]
        assert DIGEST.search(entry["reference"]), f"{entry['name']} is not digest-pinned"
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", entry["amd64_digest"]), entry["name"]
        assert entry["status"] in {"pinned", "interim"}, entry["name"]
        if entry["status"] == "interim":
            assert entry.get("status_reason"), f"{entry['name']}: an interim pin must say what replaces it"
    names = [e["name"] for e in IMAGES]
    assert len(names) == len(set(names))
    assert MANIFEST["update_owner"] and MANIFEST["architecture"] == "linux/amd64"


@pytest.mark.parametrize("rel", SCANNED)
def test_every_external_image_a_consumer_pulls_is_a_recorded_pin(rel):
    recorded = {e["reference"]: e for e in IMAGES}
    for ref in _references(rel):
        assert DIGEST.search(ref), f"{rel} pulls {ref} without a digest"
        assert ref in recorded, f"{rel} pulls {ref}, which docker/image-inputs.json does not record"
        assert rel in recorded[ref]["consumers"], f"{rel} is not a recorded consumer of {recorded[ref]['name']}"


@pytest.mark.parametrize("entry", IMAGES, ids=lambda e: e["name"])
def test_each_consumer_uses_the_recorded_pin_and_no_other_spelling(entry):
    repository = _repository(entry["reference"])
    for rel in entry["consumers"]:
        text = "\n".join(_code_lines(REPO / rel))
        assert entry["reference"] in text, f"{rel} does not use {entry['reference']}"
        # Every mention of the repository in code is the pinned reference: no stray tag or bare name.
        # A one-segment name (node, nginx) is also a command or a service, so only its image forms count there.
        # (a YAML key "postgres:" or a host "@postgres:5432" is not an image reference).
        follow = r"(?![\w/-])" if "/" in repository else r"(?=@sha256:|:\w)"
        mentions = len(re.findall(rf"(?<![\w./@]){re.escape(repository)}{follow}", text))
        assert mentions == text.count(entry["reference"]), f"{rel} also names {repository} without the pin"


@pytest.mark.parametrize("entry", DOWNLOADS, ids=lambda e: e["name"])
def test_each_download_is_verified_where_it_is_fetched(entry):
    for rel in entry["consumers"]:
        text = (REPO / rel).read_text()
        proof = entry.get("sha256") or entry.get("fingerprint")
        assert proof and proof in text, f"{rel} fetches {entry['name']} without checking {proof}"


def test_storage_staging_images_are_the_recorded_pins():
    from app.adapters.storage.gcs import GcsStorageProvider
    from app.adapters.storage.nfs import NfsStorageProvider
    from app.adapters.storage.s3 import S3StorageProvider

    recorded = {e["name"]: e["reference"] for e in IMAGES}
    assert GcsStorageProvider().staging_image() == recorded["cloud-sdk-slim"]
    assert S3StorageProvider().staging_image() == recorded["aws-cli"]
    assert NfsStorageProvider().staging_image() == recorded["busybox"]
    assert (
        GcsStorageProvider().cloud_build_copy_step("gs://b/x", "/workspace/x")["name"]
        == recorded["cloud-builders-gsutil"]
    )


def test_embedded_build_templates_use_the_recorded_pins():
    from app.services import cellxgene_image_service, environment_build_service, notebook_runtime

    recorded = {e["name"]: e["reference"] for e in IMAGES}
    assert f"FROM {recorded['python-3.11-slim']}" in cellxgene_image_service.DOCKERFILE_CONTENT
    assert f"FROM {recorded['miniconda3']}" in environment_build_service.CONDA_DOCKERFILE_TEMPLATE
    assert notebook_runtime.NOTEBOOK_BASE_IMAGE == recorded["scipy-notebook"]
