"""Verify staged candidate artifacts for the test-only S7 delivery adapter (dec-sec step 05).

Never shipped and never used by a normal installation: tests/integration/candidate_delivery/adapter.bash calls this
from the staged artifact directory when a released updater is pointed at a private candidate.

    verify.py --dir STAGED version                 print the candidate version from manifest.json
    verify.py --dir STAGED image REPO TAG          is the archive for ghcr.io/REPO:TAG present and intact?
    verify.py --dir STAGED loaded REPO < inspect   does a loaded image (docker image inspect JSON) match the record?
    verify.py --dir STAGED archive REPO            print the verified archive path (for docker load)
    verify.py --dir STAGED bundle                  print the Git bundle path once its checksum matches

`image` exits like the released updater's availability check: 0 available, 1 missing (not in the manifest, other
version, no archive), 2 the check failed (unreadable manifest, checksum mismatch, wrong platform, wrong layers, wrong
tag). Identity is the image configuration's OS, architecture and layer diff IDs, which `docker save` and
`docker image inspect` report the same way on the classic and containerd image stores.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tarfile

OK, MISSING, FAILED = 0, 1, 2


class Missing(Exception):
    pass


class Failed(Exception):
    pass


def manifest(directory: str) -> dict:
    try:
        with open(os.path.join(directory, "manifest.json"), encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data.get("images"), dict) or not data.get("version"):
            raise ValueError("no images or version")
        return data
    except (OSError, ValueError) as exc:
        raise Failed(f"the candidate manifest could not be read: {exc}") from exc


def entry(directory: str, repo: str, tag: str | None = None) -> dict:
    data = manifest(directory)
    if tag is not None and tag != data.get("tag"):
        raise Missing(f"the staged candidate is {data.get('tag')}, not {tag}")
    found = data["images"].get(repo)
    if not found:
        raise Missing(f"the staged candidate has no image for {repo}")
    return found


def archive_path(directory: str, record: dict) -> str:
    path = os.path.normpath(os.path.join(directory, record.get("archive", "")))
    if not path.startswith(os.path.normpath(directory) + os.sep):
        raise Failed("the archive path leaves the staged directory")
    if not os.path.isfile(path):
        raise Missing(f"the archive {record.get('archive')} is not staged")
    return path


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_archive(directory: str, repo: str, tag: str) -> str:
    record = entry(directory, repo, tag)
    path = archive_path(directory, record)
    if _sha256(path) != record.get("sha256"):
        raise Failed(f"{record['archive']}: checksum does not match the manifest")
    try:
        with tarfile.open(path) as tar:
            saved = json.load(tar.extractfile("manifest.json"))
            if len(saved) != 1:
                raise Failed(f"{record['archive']}: expected one image, found {len(saved)}")
            config = json.load(tar.extractfile(saved[0]["Config"]))
            tags = saved[0].get("RepoTags") or []
    except (tarfile.TarError, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise Failed(f"{record['archive']}: not a readable image archive ({exc})") from exc
    platform = f"{config.get('os')}/{config.get('architecture')}"
    if platform != "linux/amd64" or record.get("platform") != "linux/amd64":
        raise Failed(f"{record['archive']}: platform {platform}, expected linux/amd64")
    if (config.get("rootfs") or {}).get("diff_ids") != record.get("diff_ids"):
        raise Failed(f"{record['archive']}: layers do not match the manifest")
    if record.get("reference") not in tags or record.get("reference") != f"ghcr.io/{repo}:{tag}":
        raise Failed(f"{record['archive']}: tag {tags} is not ghcr.io/{repo}:{tag}")
    return path


def check_loaded(directory: str, repo: str, inspect: dict) -> None:
    record = entry(directory, repo)
    platform = f"{inspect.get('Os')}/{inspect.get('Architecture')}"
    if platform != "linux/amd64":
        raise Failed(f"loaded {repo}: platform {platform}, expected linux/amd64")
    if (inspect.get("RootFS") or {}).get("Layers") != record.get("diff_ids"):
        raise Failed(f"loaded {repo}: layers do not match the manifest")


def check_bundle(directory: str) -> str:
    record = manifest(directory).get("bundle") or {}
    path = archive_path(directory, {"archive": record.get("file", "")})
    if _sha256(path) != record.get("sha256"):
        raise Failed(f"{record.get('file')}: checksum does not match the manifest")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("version")
    image = sub.add_parser("image")
    image.add_argument("repo")
    image.add_argument("tag")
    archive = sub.add_parser("archive")
    archive.add_argument("repo")
    sub.add_parser("bundle")
    loaded = sub.add_parser("loaded")
    loaded.add_argument("repo")
    args = parser.parse_args(argv)
    try:
        if args.command == "version":
            print(manifest(args.dir)["version"])
        elif args.command == "image":
            check_archive(args.dir, args.repo, args.tag)
        elif args.command == "bundle":
            print(check_bundle(args.dir))
        elif args.command == "archive":
            data = manifest(args.dir)
            print(check_archive(args.dir, args.repo, data["tag"]))
        else:
            try:
                inspect = json.load(sys.stdin)
            except ValueError as exc:
                raise Failed(f"loaded {args.repo}: unreadable inspect output") from exc
            check_loaded(args.dir, args.repo, inspect[0] if isinstance(inspect, list) else inspect)
    except Missing as exc:
        print(f"candidate artifact missing: {exc}", file=sys.stderr)
        return MISSING
    except Failed as exc:
        print(f"candidate artifact check failed: {exc}", file=sys.stderr)
        return FAILED
    return OK


if __name__ == "__main__":
    sys.exit(main())
