"""Whether the CloudWatch agent's effective inputs can select Docker's container logs (review rounds 9 and 10).

``python3 installer/cloudwatch_inputs.py <dir>`` reads every file in <dir> (private copies of the agent's
configuration files, made by ``bioaf cloudwatch_agent_container_collection``; each copy is named after its path
relative to the agent's configuration directory, with ``/`` written as ``__``) and prints ``overlap`` or ``none``.

Only the agent's effective log inputs decide: every ``file_path`` value. JSON inputs (``*.json`` and every fragment
in ``amazon-cloudwatch-agent.d``) must decode as JSON, so escapes are resolved; TOML ``file_path`` entries are
decoded as TOML basic or literal strings. A path is normalized (``.``, ``..`` and repeated slashes) and overlaps
when it names the container log directory or when its literal prefix, up to the first wildcard, can reach it
(CloudWatch ``file_path`` accepts globs). Other values, such as a log group name, never decide. Anything that
cannot be decoded, or any other file that names ``file_path``, is uncertain: the program exits nonzero, which the
caller treats as unknown. Standard library only (the host's python3).
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import sys
from collections.abc import Iterator

TARGET = "/var/lib/docker/containers/"
_WILDCARD = re.compile(r"[*?\[{]")
_TOML_ENTRY = re.compile(r"""^\s*file_path\s*=\s*(?:"((?:[^"\\]|\\.)*)"|'([^']*)')\s*(?:#.*)?$""")


class Uncertain(Exception):
    """An input that cannot be decoded: the caller treats overlap as unknown."""


def normalized(path: str) -> str:
    """``path`` with ``.``, ``..`` and repeated slashes resolved (a trailing slash is kept)."""
    result = posixpath.normpath(path)
    if result.startswith("//"):
        result = "/" + result.lstrip("/")
    return result + "/" if path.endswith("/") and result != "/" else result


def overlaps(path: str) -> bool:
    """Whether one configured ``file_path`` can select a file under the container log directory."""
    if not path.startswith("/"):
        raise Uncertain(f"a file_path that is not absolute: {path!r}")
    value = normalized(path)
    wildcard = _WILDCARD.search(value)
    if wildcard is None:
        return value.startswith(TARGET) or value == TARGET.rstrip("/")
    prefix = value[: wildcard.start()]
    return TARGET.startswith(prefix) or prefix.startswith(TARGET)


def _json_paths(node: object) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "file_path":
                if not isinstance(value, str):
                    raise Uncertain("a file_path that is not a string")
                yield value
            else:
                yield from _json_paths(value)
    elif isinstance(node, list):
        for value in node:
            yield from _json_paths(value)


def _toml_paths(text: str) -> Iterator[str]:
    for line in text.splitlines():
        if "file_path" not in line:
            continue
        match = _TOML_ENTRY.match(line)
        if match is None:
            raise Uncertain("a file_path entry that cannot be decoded")
        basic, literal = match.groups()
        yield json.loads(f'"{basic}"') if basic is not None else literal


def paths_of(name: str, text: str) -> list[str]:
    """The ``file_path`` values one configuration file gives the agent."""
    relative = name.split("__", 1)[1] if "__" in name else name
    if relative.endswith(".json") or relative.startswith("amazon-cloudwatch-agent.d__"):
        try:
            return list(_json_paths(json.loads(text)))
        except ValueError as exc:
            raise Uncertain(f"{relative} is not valid JSON") from exc
    if relative.endswith(".toml"):
        return list(_toml_paths(text))
    if "file_path" in text:
        raise Uncertain(f"{relative} names file_path in a format that is not decoded")
    return []


def main(directory: str) -> str:
    found = False
    for name in sorted(os.listdir(directory)):
        with open(os.path.join(directory, name), encoding="utf-8") as handle:
            found = any(overlaps(path) for path in paths_of(name, handle.read())) or found
    return "overlap" if found else "none"


if __name__ == "__main__":
    try:
        print(main(sys.argv[1]))
    except (Uncertain, OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"unknown: {exc}", file=sys.stderr)
        sys.exit(2)
