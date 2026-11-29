#!/usr/bin/env python3
"""Copy reviewed DHI Community bases to public bioAF GHCR repositories (docker/base-images.json).

    python3 scripts/base_images.py resolve
        Print each upstream base's current index digest beside the reviewed one. Needs a dhi.io login.

    python3 scripts/base_images.py copy
        For every base with a reviewed digest: refuse if upstream moved since review, verify the upstream signature,
        copy the image with its signatures and attestations (cosign copy), then prove the copy has the same digest and
        pulls with an empty Docker configuration. Needs a dhi.io login and GHCR write access.

Runs only in .github/workflows/base-images.yml, never with pull request code. Application builds never run this.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Protocol

MANIFEST = Path("docker") / "base-images.json"
TARGET = re.compile(r"ghcr\.io/bioaf/base-[a-z0-9-]+:[\w.-]+")
# Docker's published DHI signing key, committed after review (docker/DEPENDENCIES.md). Absent: no copy.
SIGNING_KEY = Path("docker") / "keys" / "dhi-signing.pub"


class CopyRefused(Exception):
    """The base was not copied, and why."""


class Registry(Protocol):
    def digest(self, ref: str, *, anonymous: bool = False) -> str | None: ...
    def verify(self, ref: str) -> None: ...
    def copy(self, src: str, dst: str) -> None: ...


def load(root: Path) -> list[dict]:
    return json.loads((root / MANIFEST).read_text())["bases"]


class Crane:
    """Registry access through crane and cosign, which the workflow installs."""

    def __init__(self, signing_key: Path | None = None):
        self.signing_key = signing_key

    def digest(self, ref: str, *, anonymous: bool = False) -> str | None:
        env = dict(os.environ)
        if anonymous:
            config = Path(tempfile.mkdtemp())
            (config / "config.json").write_text("{}")
            env["DOCKER_CONFIG"] = str(config)
        try:
            out = subprocess.run(["crane", "digest", ref], capture_output=True, text=True, check=True, env=env)
        except subprocess.CalledProcessError:
            return None
        return out.stdout.strip() or None

    def verify(self, ref: str) -> None:
        if self.signing_key is None or not self.signing_key.is_file():
            raise CopyRefused(f"no reviewed DHI signing key at {SIGNING_KEY}; nothing is copied unverified")
        subprocess.run(["cosign", "verify", "--key", str(self.signing_key), ref], check=True, capture_output=True)

    def copy(self, src: str, dst: str) -> None:
        subprocess.run(["cosign", "copy", "--force", src, dst], check=True)


def copy_one(entry: dict, registry: Registry) -> dict:
    name, upstream, target, reviewed = entry["name"], entry["upstream"], entry["target"], entry["reviewed_digest"]
    if not TARGET.fullmatch(target):
        raise CopyRefused(f"{name}: target {target} is not a ghcr.io/bioaf/base-* repository")
    if not reviewed:
        raise CopyRefused(f"{name}: not reviewed; record its upstream digest in {MANIFEST} first")
    current = registry.digest(upstream)
    if current != reviewed:
        raise CopyRefused(f"{name}: upstream moved since review ({current}, reviewed {reviewed})")
    source = f"{upstream.rsplit(':', 1)[0]}@{reviewed}"
    registry.verify(source)
    registry.copy(source, target)
    copied = registry.digest(target)
    if copied != reviewed:
        raise CopyRefused(f"{name}: the copy at {target} is {copied}, not {reviewed}")
    anonymous = registry.digest(target, anonymous=True)
    if anonymous != reviewed:
        raise CopyRefused(f"{name}: {target} does not pull anonymously (make the package public)")
    return {"name": name, "upstream_digest": reviewed, "copied_digest": copied, "anonymous": True}


def resolve(entries: list[dict], registry: Registry) -> list[dict]:
    return [
        {
            "name": e["name"],
            "upstream": e["upstream"],
            "digest": registry.digest(e["upstream"]),
            "reviewed_digest": e["reviewed_digest"],
        }
        for e in entries
    ]


def main(argv: list[str]) -> int:
    if argv not in (["resolve"], ["copy"]):
        print("usage: base_images.py resolve|copy", file=sys.stderr)
        return 64
    root = Path(__file__).resolve().parents[1]
    entries = load(root)
    registry = Crane(root / SIGNING_KEY)
    if argv == ["resolve"]:
        for item in resolve(entries, registry):
            print(json.dumps(item))
        return 0
    failed = 0
    for entry in entries:
        try:
            print(json.dumps(copy_one(entry, registry)))
        except (CopyRefused, subprocess.CalledProcessError) as exc:
            failed = 1
            print(f"refused: {exc}", file=sys.stderr)
    return failed


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
