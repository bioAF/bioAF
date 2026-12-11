"""Which Bats suites each CI job runs (tests/shell/suites.json; dec-sec step 05).

Every tests/shell/*.bats file belongs to exactly one group: ``shell`` (the Shell Tests job) or one of the transport
fixture shards (``crypto-fixtures-1``, ``crypto-fixtures-2``). ``check`` validates the manifest; ``list <group>``
validates it and prints that group's suites as repository paths, one per line. An unassigned, duplicated or missing
suite, a missing or unknown group, or an unreadable manifest fails with the reason and prints no list, so a job can
never run a silently shortened selection.

Standard library only; run from the repository root:

    python3 scripts/ci/shell_suites.py check
    python3 scripts/ci/shell_suites.py list crypto-fixtures-1
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

GROUPS = ("shell", "crypto-fixtures-1", "crypto-fixtures-2")
SHELL_DIR = Path("tests") / "shell"
MANIFEST = SHELL_DIR / "suites.json"


class ManifestError(Exception):
    pass


def load(root: Path) -> dict[str, list[str]]:
    try:
        groups = json.loads((root / MANIFEST).read_text(encoding="utf-8"))["groups"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ManifestError(f"{MANIFEST} could not be read: {exc}") from exc
    if not isinstance(groups, dict):
        raise ManifestError(f"{MANIFEST}: groups must be an object")
    problems: list[str] = []
    for name in GROUPS:
        if name not in groups:
            problems.append(f"missing group {name}")
    for name in groups:
        if name not in GROUPS:
            problems.append(f"unknown group {name}")
    seen: dict[str, str] = {}
    for group, suites in groups.items():
        if not isinstance(suites, list) or not all(isinstance(s, str) for s in suites):
            problems.append(f"group {group} must be a list of file names")
            continue
        for suite in suites:
            if "/" in suite or "\\" in suite or not suite.endswith(".bats"):
                problems.append(f"{suite} in {group} is not a tests/shell/*.bats file name")
                continue
            if suite in seen:
                problems.append(f"{suite} is listed in both {seen[suite]} and {group}")
            seen[suite] = group
            if not (root / SHELL_DIR / suite).is_file():
                problems.append(f"{suite} in {group} does not exist")
    for path in sorted((root / SHELL_DIR).glob("*.bats")):
        if path.name not in seen:
            problems.append(f"{path.name} is not assigned to any group")
    if problems:
        raise ManifestError("; ".join(problems))
    return groups


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    listing = sub.add_parser("list")
    listing.add_argument("group", choices=GROUPS)
    args = parser.parse_args(argv)
    try:
        groups = load(Path.cwd())
    except ManifestError as exc:
        print(f"::error::Bats suite manifest: {exc}")
        return 1
    if args.command == "list":
        for suite in groups[args.group]:
            print((SHELL_DIR / suite).as_posix())
    else:
        print(f"Bats suite manifest OK: {sum(len(v) for v in groups.values())} suites in {len(GROUPS)} groups")
    return 0


if __name__ == "__main__":
    sys.exit(main())
