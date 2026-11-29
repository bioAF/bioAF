#!/usr/bin/env python3
"""Print the RELEASE_NOTES.md section for one release from the entries under changes/unreleased/.

    python3 scripts/ci/assemble_release_section.py <tag> <unreleased-dir>

Entries are read in sorted filename order (README.md is the directory's instructions, not an entry). Content under
the same "### " heading in several entries is listed under that heading once, in the order the headings first
appear; content before any heading leads the section. Each heading's body keeps its entries' lines as written.
"""

from __future__ import annotations

import sys
from pathlib import Path


def _blocks(text: str) -> list[tuple[str | None, list[str]]]:
    blocks: list[tuple[str | None, list[str]]] = [(None, [])]
    for line in text.splitlines():
        if line.startswith("### "):
            blocks.append((line.rstrip(), []))
        else:
            blocks[-1][1].append(line.rstrip())
    return blocks


def _trimmed(lines: list[str]) -> list[str]:
    start, end = 0, len(lines)
    while start < end and not lines[start]:
        start += 1
    while end > start and not lines[end - 1]:
        end -= 1
    return lines[start:end]


def assemble(tag: str, unreleased: Path) -> str:
    grouped: dict[str | None, list[str]] = {None: []}
    for entry in sorted(p for p in unreleased.glob("*.md") if p.is_file() and p.name != "README.md"):
        for heading, lines in _blocks(entry.read_text()):
            body = _trimmed(lines)
            if body:
                grouped.setdefault(heading, []).extend(body)
    parts = [f"## {tag}\n"]
    for heading, body in grouped.items():
        if not body:
            continue
        parts.append(("" if heading is None else f"{heading}\n\n") + "\n".join(body) + "\n")
    return "\n".join(parts) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    sys.stdout.write(assemble(argv[0], Path(argv[1])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
