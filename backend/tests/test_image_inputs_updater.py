"""The reviewed pin updater (scripts/image_inputs.py): reports drift and moves a pin everywhere at once.

Dependabot can see Dockerfiles and Compose files, but not the recipes bioAF renders from Python strings or the
staging images its adapters return. The updater moves a recorded pin in the inventory and in every consumer the
inventory names, so a refresh cannot leave a generated template behind. It never decides on its own: ``drift``
only reports, and ``apply`` takes the exact new reference a maintainer reviewed.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "image_inputs.py"

OLD = "busybox:1.36.1@sha256:" + "a" * 64
NEW = "busybox:1.37.0@sha256:" + "b" * 64


@pytest.fixture(scope="module")
def updater():
    spec = importlib.util.spec_from_file_location("image_inputs", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "docker").mkdir()
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "staging.py").write_text(f'def staging_image():\n    return "{OLD}"\n')
    (tmp_path / "app" / "other.py").write_text(f"# unrelated file mentioning {OLD}\n")
    manifest = {
        "images": [
            {
                "name": "busybox",
                "reference": OLD,
                "amd64_digest": "sha256:" + "c" * 64,
                "consumers": ["app/staging.py"],
            }
        ],
        "downloads": [],
    }
    (tmp_path / "docker" / "image-inputs.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return tmp_path


def test_apply_moves_the_pin_in_the_inventory_and_every_named_consumer(updater, tree):
    changed = updater.apply(tree, "busybox", NEW, amd64_digest="sha256:" + "d" * 64)

    assert changed == ["app/staging.py", "docker/image-inputs.json"]
    assert NEW in (tree / "app" / "staging.py").read_text()
    entry = json.loads((tree / "docker" / "image-inputs.json").read_text())["images"][0]
    assert entry["reference"] == NEW and entry["amd64_digest"] == "sha256:" + "d" * 64
    # Files the inventory does not name are left alone.
    assert OLD in (tree / "app" / "other.py").read_text()


def test_apply_refuses_an_unpinned_reference_or_another_repository(updater, tree):
    with pytest.raises(ValueError):
        updater.apply(tree, "busybox", "busybox:1.37.0", amd64_digest="sha256:" + "d" * 64)
    with pytest.raises(ValueError):
        updater.apply(tree, "busybox", "alpine:3.20@sha256:" + "b" * 64, amd64_digest="sha256:" + "d" * 64)
    assert OLD in (tree / "app" / "staging.py").read_text()


def test_apply_refuses_when_a_consumer_no_longer_holds_the_recorded_pin(updater, tree):
    (tree / "app" / "staging.py").write_text('def staging_image():\n    return "busybox:stable"\n')
    with pytest.raises(ValueError, match="app/staging.py"):
        updater.apply(tree, "busybox", NEW, amd64_digest="sha256:" + "d" * 64)
    assert json.loads((tree / "docker" / "image-inputs.json").read_text())["images"][0]["reference"] == OLD


def test_drift_reports_a_tag_that_now_resolves_elsewhere_without_changing_anything(updater, tree):
    before = (tree / "docker" / "image-inputs.json").read_text()
    resolved = {"busybox:1.36.1": "sha256:" + "e" * 64}

    report = updater.drift(tree, resolve=lambda ref: resolved[ref])

    assert report == [
        {"name": "busybox", "tag": "busybox:1.36.1", "recorded": "sha256:" + "a" * 64, "current": "sha256:" + "e" * 64}
    ]
    assert (tree / "docker" / "image-inputs.json").read_text() == before


def test_drift_is_empty_when_every_tag_still_resolves_to_its_pin(updater, tree):
    assert updater.drift(tree, resolve=lambda ref: "sha256:" + "a" * 64) == []


# ---------------------------------------------------------------------------
# executable downloads (plan 05.5)
# ---------------------------------------------------------------------------


@pytest.fixture
def downloads_tree(tmp_path):
    (tmp_path / "docker").mkdir()
    manifest = {
        "images": [],
        "downloads": [
            {
                "name": "terraform",
                "version": "1.17.2",
                "url": "https://releases.hashicorp.com/terraform/1.17.2/terraform_1.17.2_linux_amd64.zip",
            },
            {
                "name": "packer-plugin-amazon",
                "version": "1.8.4",
                "url": "https://releases.hashicorp.com/packer-plugin-amazon/1.8.4/packer-plugin-amazon_1.8.4_linux_amd64.zip",
            },
            {
                "name": "pgdg-apt-key",
                "url": "https://www.postgresql.org/media/keys/ACCC4CF8.asc",
                "fingerprint": "B97B",
            },
            {
                "name": "posit-r",
                "url": "https://cdn.posit.co/r/ubuntu-2604/pkgs/r-4.6.2_1_amd64.deb",
                "sha256": "a" * 64,
            },
        ],
    }
    (tmp_path / "docker" / "image-inputs.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return tmp_path


def _by_name(report):
    return {item["name"]: item for item in report}


def test_download_drift_reports_a_newer_stable_release(updater, downloads_tree):
    releases = {"terraform": ["1.10.5", "1.17.2", "1.17.3", "1.18.0-rc1"], "packer-plugin-amazon": ["1.8.4"]}

    report = _by_name(updater.download_drift(downloads_tree, releases=lambda product: releases[product]))

    assert report["terraform"] == {"name": "terraform", "recorded": "1.17.2", "latest": "1.17.3", "status": "newer"}
    assert report["packer-plugin-amazon"]["status"] == "current"


def test_a_failed_release_lookup_is_unknown_not_current(updater, downloads_tree):
    def offline(product):
        raise OSError("network unreachable")

    report = _by_name(updater.download_drift(downloads_tree, releases=offline))

    assert report["terraform"]["status"] == "unknown"
    assert "network unreachable" in report["terraform"]["detail"]
    assert report["packer-plugin-amazon"]["status"] == "unknown"


def test_non_executable_inputs_are_named_as_not_checked(updater, downloads_tree):
    report = _by_name(updater.download_drift(downloads_tree, releases=lambda product: ["1.17.2", "1.8.4"]))

    assert report["pgdg-apt-key"]["status"] == "not checked"
    assert "signing key" in report["pgdg-apt-key"]["detail"]
    assert report["posit-r"]["status"] == "not checked"
    assert "no release index" in report["posit-r"]["detail"]


def test_download_drift_changes_nothing(updater, downloads_tree):
    before = (downloads_tree / "docker" / "image-inputs.json").read_text()
    updater.download_drift(downloads_tree, releases=lambda product: ["9.9.9"])
    assert (downloads_tree / "docker" / "image-inputs.json").read_text() == before
