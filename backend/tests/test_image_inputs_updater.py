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
    (tmp_path / "app" / "nfs.py").write_text(f'def staging_image():\n    return "{OLD}"\n')
    (tmp_path / "app" / "other.py").write_text(f"# unrelated file mentioning {OLD}\n")
    manifest = {
        "images": [
            {
                "name": "busybox",
                "reference": OLD,
                "amd64_digest": "sha256:" + "c" * 64,
                "consumers": ["app/nfs.py"],
            }
        ],
        "downloads": [],
    }
    (tmp_path / "docker" / "image-inputs.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return tmp_path


def test_apply_moves_the_pin_in_the_inventory_and_every_named_consumer(updater, tree):
    changed = updater.apply(tree, "busybox", NEW, amd64_digest="sha256:" + "d" * 64)

    assert changed == ["app/nfs.py", "docker/image-inputs.json"]
    assert NEW in (tree / "app" / "nfs.py").read_text()
    entry = json.loads((tree / "docker" / "image-inputs.json").read_text())["images"][0]
    assert entry["reference"] == NEW and entry["amd64_digest"] == "sha256:" + "d" * 64
    # Files the inventory does not name are left alone.
    assert OLD in (tree / "app" / "other.py").read_text()


def test_apply_refuses_an_unpinned_reference_or_another_repository(updater, tree):
    with pytest.raises(ValueError):
        updater.apply(tree, "busybox", "busybox:1.37.0", amd64_digest="sha256:" + "d" * 64)
    with pytest.raises(ValueError):
        updater.apply(tree, "busybox", "alpine:3.20@sha256:" + "b" * 64, amd64_digest="sha256:" + "d" * 64)
    assert OLD in (tree / "app" / "nfs.py").read_text()


def test_apply_refuses_when_a_consumer_no_longer_holds_the_recorded_pin(updater, tree):
    (tree / "app" / "nfs.py").write_text('def staging_image():\n    return "busybox:stable"\n')
    with pytest.raises(ValueError, match="app/nfs.py"):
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
