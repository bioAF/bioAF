"""Pull the transport fixtures' pinned images once, by digest, inside a bounded deadline (dec-sec step 05).

Inputs are digest-pinned references: every ``*.ref`` file in ``--ref-dir`` and each ``--image-input`` name resolved in
``docker/image-inputs.json``. A reference without ``@sha256:`` is refused before anything is pulled (exit 2). Each
image is pulled for linux/amd64 and its repository digest checked. Only a clearly identified registry or download
transport failure (timeouts, resets, refused or 5xx answers, rate limits) is retried, once. Exhausted downloads, a
digest mismatch or the deadline fail with exit 3: an infrastructure failure, never a skip and never fixture evidence.

The JSON report records each image's outcome, attempts and seconds:

    python3 scripts/ci/prefetch_images.py --ref-dir tests/shell/fixtures/crypto/images \\
        --image-inputs docker/image-inputs.json --image-input cloud-sdk-slim --deadline 600 --report prefetch.json
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

EXIT_READY, EXIT_USAGE, EXIT_INFRASTRUCTURE = 0, 2, 3
PINNED = re.compile(r"^[a-z0-9][a-z0-9./_:-]*@sha256:[0-9a-f]{64}$")
TRANSIENT = re.compile(
    r"timeout|timed out|connection reset|connection refused|EOF|temporary failure|no such host|"
    r"TLS handshake|i/o timeout|toomanyrequests|too many requests|\b5\d\d\b|unexpected HTTP status: 5",
    re.IGNORECASE,
)
MAX_ATTEMPTS = 2


def references(args: argparse.Namespace) -> list[str]:
    refs: list[str] = []
    if args.ref_dir:
        for path in sorted(Path(args.ref_dir).glob("*.ref")):
            refs.append(path.read_text(encoding="utf-8").strip())
    if args.image_input:
        images = json.loads(Path(args.image_inputs).read_text(encoding="utf-8"))["images"]
        by_name = {i.get("name"): i.get("reference") for i in images}
        for name in args.image_input:
            if not by_name.get(name):
                raise ValueError(f"image input {name} is not declared in {args.image_inputs}")
            refs.append(by_name[name])
    unpinned = [r for r in refs if not PINNED.match(r)]
    if unpinned:
        raise ValueError("not pinned by digest: " + ", ".join(unpinned))
    return list(dict.fromkeys(refs))


def _digest_present(ref: str, timeout: float) -> bool:
    repo, digest = ref.split("@", 1)
    done = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", ref],
        capture_output=True,
        text=True,
        timeout=max(timeout, 1),
    )
    if done.returncode != 0:
        return False
    try:
        digests = json.loads(done.stdout.strip() or "[]")
    except ValueError:
        return False
    return any(d.endswith("@" + digest) for d in digests)


def fetch(ref: str, deadline: float) -> dict:
    row = {"reference": ref, "attempts": 0, "outcome": "not_attempted", "seconds": 0.0, "error": None}
    started = time.monotonic()
    while row["attempts"] < MAX_ATTEMPTS:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            row["outcome"] = "deadline_exceeded" if row["attempts"] else "not_attempted"
            break
        row["attempts"] += 1
        try:
            done = subprocess.run(
                ["docker", "pull", "-q", "--platform", "linux/amd64", ref],
                capture_output=True,
                text=True,
                timeout=remaining,
            )
        except subprocess.TimeoutExpired:
            row.update(outcome="deadline_exceeded", error="the pull did not finish before the preparation deadline")
            break
        if done.returncode == 0:
            ok = _digest_present(ref, deadline - time.monotonic())
            row.update(outcome="pulled" if ok else "digest_mismatch", error=None if ok else "digest not present")
            break
        message = (done.stderr or done.stdout).strip().splitlines()[-1:] or ["docker pull failed"]
        row.update(outcome="download_failed", error=message[0][:300])
        if not TRANSIENT.search(row["error"]):
            break
    row["seconds"] = round(time.monotonic() - started, 1)
    return row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ref-dir")
    parser.add_argument("--image-inputs", default="docker/image-inputs.json")
    parser.add_argument("--image-input", action="append", default=[])
    parser.add_argument("--deadline", type=float, default=600.0, help="seconds for the whole preparation")
    parser.add_argument("--report", required=True)
    args = parser.parse_args(argv)
    try:
        refs = references(args)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"::error::Fixture image preparation refused: {exc}")
        return EXIT_USAGE
    deadline = time.monotonic() + args.deadline
    rows = []
    for ref in refs:
        if time.monotonic() >= deadline:
            rows.append({"reference": ref, "attempts": 0, "outcome": "not_attempted", "seconds": 0.0, "error": None})
            continue
        rows.append(fetch(ref, deadline))
    ready = all(r["outcome"] == "pulled" for r in rows)
    report = {
        "status": "ready" if ready else "infrastructure_failure",
        "deadline_seconds": args.deadline,
        "images": rows,
    }
    Path(args.report).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for r in rows:
        print(f"{r['outcome']:18} {r['attempts']} {r['seconds']:7.1f}s {r['reference']}")
    if ready:
        return EXIT_READY
    print("::error::Fixture images could not be prepared: an infrastructure failure, not a fixture result.")
    return EXIT_INFRASTRUCTURE


if __name__ == "__main__":
    sys.exit(main())
