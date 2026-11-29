#!/usr/bin/env python3
"""Review helper for docker/image-inputs.json (docker/DEPENDENCIES.md).

    python3 scripts/image_inputs.py drift
        For each recorded image with a tag, resolve the tag now (crane, anonymously) and list the ones whose
        index digest moved. Changes nothing.

    python3 scripts/image_inputs.py apply <name> <new-reference> --amd64-digest sha256:...
        Replace one recorded pin in the inventory and in every consumer the inventory names, after checking that
        each consumer still holds the recorded pin. The new reference must keep the repository and carry a digest.

Nothing here decides an update: a maintainer reviews the upstream change, applies it, and the pull request runs the
image builds and backend/tests/test_image_inputs.py.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

MANIFEST = Path("docker") / "image-inputs.json"
PINNED = re.compile(r"^(?P<name>[^@]+)@(?P<digest>sha256:[0-9a-f]{64})$")


def _repository(reference: str) -> str:
    name = reference.split("@", 1)[0]
    return name.rsplit(":", 1)[0] if ":" in name.rsplit("/", 1)[-1] else name


def _tag(reference: str) -> str | None:
    name = reference.split("@", 1)[0]
    return name if ":" in name.rsplit("/", 1)[-1] else None


def _load(root: Path) -> dict:
    return json.loads((root / MANIFEST).read_text())


def _write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def apply(root: Path, name: str, new_reference: str, *, amd64_digest: str) -> list[str]:
    """Move one pin everywhere it is recorded; return the files changed (sorted)."""
    manifest = _load(root)
    entry = next((e for e in manifest["images"] if e["name"] == name), None)
    if entry is None:
        raise ValueError(f"{name} is not recorded in {MANIFEST}")
    if not PINNED.match(new_reference):
        raise ValueError(f"{new_reference} carries no sha256 digest")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", amd64_digest):
        raise ValueError("the linux/amd64 digest must be sha256:<64 hex>")
    old = entry["reference"]
    if _repository(new_reference) != _repository(old):
        raise ValueError(f"{new_reference} is not {_repository(old)}; a different repository is a new input")
    texts = {}
    for rel in entry["consumers"]:
        text = (root / rel).read_text()
        if old not in text:
            raise ValueError(f"{rel} no longer holds {old}; reconcile it before moving the pin")
        texts[rel] = text.replace(old, new_reference)
    for rel, text in texts.items():
        _write(root / rel, text)
    entry["reference"] = new_reference
    entry["amd64_digest"] = amd64_digest
    _write(root / MANIFEST, json.dumps(manifest, indent=2) + "\n")
    return sorted([*texts, str(MANIFEST)])


def _crane_digest(reference: str) -> str:
    env = {**os.environ, "DOCKER_CONFIG": tempfile.mkdtemp()}  # anonymous, like every consuming build
    return subprocess.run(
        ["crane", "digest", reference], capture_output=True, text=True, check=True, env=env
    ).stdout.strip()


def drift(root: Path, *, resolve: Callable[[str], str] = _crane_digest) -> list[dict[str, str]]:
    """Recorded tags whose index digest is no longer the pinned one."""
    report = []
    for entry in _load(root)["images"]:
        tag = _tag(entry["reference"])
        if tag is None:
            continue
        recorded = PINNED.match(entry["reference"])["digest"]
        current = resolve(tag)
        if current != recorded:
            report.append({"name": entry["name"], "tag": tag, "recorded": recorded, "current": current})
    return report


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("drift")
    a = sub.add_parser("apply")
    a.add_argument("name")
    a.add_argument("reference")
    a.add_argument("--amd64-digest", required=True)
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    if args.command == "drift":
        report = drift(root)
        for item in report:
            print(f"{item['name']}: {item['tag']} now {item['current']} (recorded {item['recorded']})")
        return 1 if report else 0
    for rel in apply(root, args.name, args.reference, amd64_digest=args.amd64_digest):
        print(f"updated {rel}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
