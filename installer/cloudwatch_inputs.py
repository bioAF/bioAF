"""Whether the CloudWatch agent's effective inputs can select Docker's container logs (review round 9, finding 2).

``python3 installer/cloudwatch_inputs.py <dir>`` reads every file in <dir> (private copies of the agent's
configuration files, the main file and every fragment, made by ``bioaf cloudwatch_agent_container_collection``) and
prints ``overlap`` or ``none``. JSON files are decoded, so escapes such as ``\\/`` are resolved, and every string in
them is checked; other formats are checked by their path tokens. A path overlaps when it names the container log
directory or when its literal prefix, up to the first wildcard, can reach it (CloudWatch ``file_path`` accepts
globs). Any failure to read or decode exits nonzero, which the caller treats as unknown. Standard library only (the
host's python3, 3.10 or later).
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterator

TARGET = "/var/lib/docker/containers/"
_WILDCARD = re.compile(r"[*?\[{]")
_PATH_TOKEN = re.compile(r"/[^\s\"',;\])]*")


def overlaps(value: str) -> bool:
    """Whether one configured value can select a file under the container log directory."""
    if value == "docker" or TARGET.rstrip("/") in value:
        return True
    if not value.startswith("/"):
        return False
    wildcard = _WILDCARD.search(value)
    if wildcard is None:
        return value.startswith(TARGET)
    prefix = value[: wildcard.start()]
    return TARGET.startswith(prefix) or prefix.startswith(TARGET)


def _strings(node: object) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)


def values_of(text: str) -> list[str]:
    """The values one configuration file names: every JSON string, else every path token."""
    try:
        return list(_strings(json.loads(text)))
    except ValueError:
        return _PATH_TOKEN.findall(text.replace("\\/", "/"))


def main(directory: str) -> str:
    found = False
    for name in sorted(os.listdir(directory)):
        with open(os.path.join(directory, name), encoding="utf-8") as handle:
            found = any(overlaps(value) for value in values_of(handle.read())) or found
    return "overlap" if found else "none"


if __name__ == "__main__":
    print(main(sys.argv[1]))
