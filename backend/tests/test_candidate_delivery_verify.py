"""Candidate artifact verification for the S7 delivery adapter (tests/integration/candidate_delivery/verify.py).

dec-sec step 05, test-only: a released updater installs a private candidate from staged, verified artifacts instead of
GitHub and ghcr.io. Before anything is loaded, each image archive must exist, match its recorded SHA-256, be a
linux/amd64 image carrying exactly the recorded layers, and be tagged as the image the updater expects; the Git bundle
must match its checksum and carry the candidate tag. Exit codes follow the released updater's contract for image
availability: 0 available, 1 missing, 2 the check failed (corrupt, wrong platform, wrong identity). Archives are
built here in the `docker save` layout, so no Docker is needed.

Standard library only.
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
VERIFY = REPO / "tests" / "integration" / "candidate_delivery" / "verify.py"
VERSION = "2026.12.9001"


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def save_archive(
    path: Path, repo: str, *, arch="amd64", os_="linux", layers=(b"layer-a", b"layer-b"), tag=None, oci=True
) -> dict:
    """A tar shaped like `docker save` output (manifest.json plus blobs; OCI index too when oci=True)."""
    diff_ids = [_sha(layer) for layer in layers]
    config = json.dumps({"architecture": arch, "os": os_, "rootfs": {"type": "layers", "diff_ids": diff_ids}}).encode()
    config_name = "blobs/sha256/" + hashlib.sha256(config).hexdigest()
    ref = f"ghcr.io/{repo}:v{VERSION}" if tag is None else tag
    files = {
        config_name: config,
        "manifest.json": json.dumps([{"Config": config_name, "RepoTags": [ref], "Layers": []}]).encode(),
    }
    if oci:
        files["index.json"] = json.dumps({"schemaVersion": 2, "manifests": []}).encode()
    with tarfile.open(path, "w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return {"diff_ids": diff_ids}


@pytest.fixture
def staged(tmp_path):
    images = tmp_path / "images"
    images.mkdir()
    manifest: dict[str, Any] = {"version": VERSION, "tag": f"v{VERSION}", "images": {}}
    for repo in ("bioaf/bioaf-backend", "bioaf/bioaf-backend-init", "bioaf/bioaf-frontend", "bioaf/bioaf-cellxgene"):
        archive = images / (repo.split("/")[1] + ".tar")
        info = save_archive(archive, repo)
        manifest["images"][repo] = {
            "archive": f"images/{archive.name}",
            "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "platform": "linux/amd64",
            "reference": f"ghcr.io/{repo}:v{VERSION}",
            "diff_ids": info["diff_ids"],
        }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    return tmp_path


def run(staged: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", str(VERIFY), "--dir", str(staged), *args], capture_output=True, text=True
    )


def test_a_complete_candidate_image_is_available(staged):
    done = run(staged, "image", "bioaf/bioaf-backend", f"v{VERSION}")
    assert done.returncode == 0, done.stdout + done.stderr


def test_an_image_the_manifest_does_not_carry_is_missing(staged):
    assert run(staged, "image", "bioaf/bioaf-other", f"v{VERSION}").returncode == 1


def test_another_version_is_missing(staged):
    assert run(staged, "image", "bioaf/bioaf-backend", "v2026.12.26").returncode == 1


def test_a_missing_archive_is_missing(staged):
    (staged / "images" / "bioaf-backend.tar").unlink()
    done = run(staged, "image", "bioaf/bioaf-backend", f"v{VERSION}")
    assert done.returncode == 1 and "bioaf-backend.tar" in done.stdout + done.stderr


def test_a_corrupt_archive_fails_the_check(staged):
    with open(staged / "images" / "bioaf-backend.tar", "ab") as f:
        f.write(b"\0" * 10)
    done = run(staged, "image", "bioaf/bioaf-backend", f"v{VERSION}")
    assert done.returncode == 2 and "checksum" in (done.stdout + done.stderr).lower()


def _rebuild(staged: Path, repo: str, **kwargs) -> None:
    archive = staged / "images" / (repo.split("/")[1] + ".tar")
    save_archive(archive, repo, **kwargs)
    manifest = json.loads((staged / "manifest.json").read_text())
    manifest["images"][repo]["sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    (staged / "manifest.json").write_text(json.dumps(manifest))


@pytest.mark.parametrize(
    ("kwargs", "word"),
    [
        ({"arch": "arm64"}, "platform"),
        ({"os_": "windows"}, "platform"),
        ({"layers": (b"other",)}, "layers"),
        ({"tag": "ghcr.io/bioaf/bioaf-backend:v2026.12.26"}, "tag"),
    ],
)
def test_a_consistent_archive_with_the_wrong_content_fails_the_check(staged, kwargs, word):
    _rebuild(staged, "bioaf/bioaf-backend", **kwargs)
    done = run(staged, "image", "bioaf/bioaf-backend", f"v{VERSION}")
    assert done.returncode == 2 and word in (done.stdout + done.stderr).lower()


def test_a_classic_store_archive_without_an_oci_index_is_accepted(staged):
    _rebuild(staged, "bioaf/bioaf-backend", oci=False)
    assert run(staged, "image", "bioaf/bioaf-backend", f"v{VERSION}").returncode == 0


def test_an_unreadable_manifest_fails_the_check(staged):
    (staged / "manifest.json").write_text("{")
    assert run(staged, "image", "bioaf/bioaf-backend", f"v{VERSION}").returncode == 2


def test_the_manifest_version_is_reported(staged):
    done = run(staged, "version")
    assert done.returncode == 0 and done.stdout.strip() == VERSION


def test_loaded_identity_must_match_the_recorded_layers(staged):
    entry = json.loads((staged / "manifest.json").read_text())["images"]["bioaf/bioaf-backend"]
    inspect = json.dumps({"Architecture": "amd64", "Os": "linux", "RootFS": {"Layers": entry["diff_ids"]}})
    ok = subprocess.run(
        [sys.executable, "-I", str(VERIFY), "--dir", str(staged), "loaded", "bioaf/bioaf-backend"],
        input=inspect,
        capture_output=True,
        text=True,
    )
    assert ok.returncode == 0, ok.stderr
    wrong = json.dumps({"Architecture": "amd64", "Os": "linux", "RootFS": {"Layers": entry["diff_ids"][:1]}})
    bad = subprocess.run(
        [sys.executable, "-I", str(VERIFY), "--dir", str(staged), "loaded", "bioaf/bioaf-backend"],
        input=wrong,
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 2


def test_the_bundle_is_returned_only_when_its_checksum_matches(staged):
    bundle = staged / "source.bundle"
    bundle.write_bytes(b"bundle-bytes")
    manifest = json.loads((staged / "manifest.json").read_text())
    manifest["bundle"] = {"file": "source.bundle", "sha256": hashlib.sha256(b"bundle-bytes").hexdigest()}
    (staged / "manifest.json").write_text(json.dumps(manifest))
    done = run(staged, "bundle")
    assert done.returncode == 0 and done.stdout.strip() == str(bundle)
    bundle.write_bytes(b"tampered")
    assert run(staged, "bundle").returncode == 2
    bundle.unlink()
    assert run(staged, "bundle").returncode == 1
