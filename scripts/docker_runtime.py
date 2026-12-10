"""Docker runtime and image-store discovery shared by host tooling (dec-sec steps 00 and 01).

One strict classifier for ``docker info --format '{{json .}}'``, used by host status
(``scripts/host_os_status.py``), host maintenance (``installer/host_maintenance_steps.sh``) and the
cryptography diagnostics (``scripts/security/crypto_diagnostics.py``):

- ``containerd``: exactly one ``driver-type`` entry in ``DriverStatus`` whose value is exactly
  ``io.containerd.snapshotter.v1``, and a ``Driver`` that is not a classic graph driver.
- ``classic``: ``Driver`` is a known graph driver and ``DriverStatus`` has no ``driver-type`` entry.
- ``unknown``: anything else, including unreadable, malformed, contradictory or unrecognized evidence.
  A readable answer without the containerd marker is not enough to call a store classic.

Python 3.10 and the standard library only. Consumers load this file by path (``python3 -I`` on 3.11+
does not put the script directory on ``sys.path``).

Command line (reads the JSON on stdin):
  ``store``               prints the store
  ``maintenance-fields``  prints ``<engine> <store> <data-root>``; exits 1 if Docker's answer is unreadable
"""

from __future__ import annotations

import json
import sys

CONTAINERD_MARKER = "io.containerd.snapshotter.v1"
CLASSIC_DRIVERS = frozenset({"overlay2", "fuse-overlayfs", "btrfs", "zfs", "vfs"})


def parse_info(text: str | None) -> dict | None:
    """The ``docker info`` object, or None if the text is not a readable answer from a daemon."""
    if not text:
        return None
    try:
        info = json.loads(text)
    except ValueError:
        return None
    if not isinstance(info, dict) or not isinstance(info.get("ServerVersion"), str) or not info["ServerVersion"]:
        return None
    return info


def classify_image_store(info: object) -> str:
    """``containerd``, ``classic`` or ``unknown`` for one ``docker info`` object."""
    if not isinstance(info, dict):
        return "unknown"
    driver = info.get("Driver")
    if not isinstance(driver, str) or not driver:
        return "unknown"
    status = info.get("DriverStatus")
    if status is None:
        status = []
    if not isinstance(status, list):
        return "unknown"
    driver_types = []
    for pair in status:
        if not isinstance(pair, list) or not pair or not isinstance(pair[0], str):
            return "unknown"
        if pair[0] == "driver-type":
            if len(pair) != 2 or not isinstance(pair[1], str):
                return "unknown"
            driver_types.append(pair[1])
        elif len(pair) != 2:
            return "unknown"
    if not driver_types:
        return "classic" if driver in CLASSIC_DRIVERS else "unknown"
    if driver_types == [CONTAINERD_MARKER] and driver not in CLASSIC_DRIVERS:
        return "containerd"
    return "unknown"


def _maintenance_fields(text: str) -> int:
    info = parse_info(text)
    if info is None:
        return 1
    root = info.get("DockerRootDir")
    root = root if isinstance(root, str) and root.startswith("/") and " " not in root else ""
    print(info["ServerVersion"].split()[0], classify_image_store(info), root)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in ("store", "maintenance-fields"):
        print("usage: docker_runtime.py store|maintenance-fields  (docker info JSON on stdin)", file=sys.stderr)
        return 2
    text = sys.stdin.read(1 << 20)
    if argv[0] == "store":
        print(classify_image_store(parse_info(text)))
        return 0
    return _maintenance_fields(text)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
