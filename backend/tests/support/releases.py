"""Which Alembic revision each released bioAF version installs (plan 9, section 5).

Every previously released install may still exist and may skip any number of releases, so the
historical upgrade matrix starts from each release's schema. This maps tags to that starting point
from local Git objects, never from a census of installs::

    python -m tests.support.releases --write    # regenerate tests/release_revisions.json

Each entry records the tag, its commit, the Alembic head it installs, and the Git tree hash of
``backend/alembic/versions`` (the migration-tree fingerprint). Releases with the same tree build the
same schema and share a basic upgrade case. A different tree with the same head is a distinct case
unless its difference is recorded as semantically equivalent (``EQUIVALENT_EDITS``).
"""

from __future__ import annotations

import ast
import copy
import functools
import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
MAPPING = Path(__file__).resolve().parent.parent / "release_revisions.json"
VERSIONS = "backend/alembic/versions"
RELEASE_TAG = re.compile(r"^v\d+\.\d+\.\d+$")

# Published migration files edited after release (follow-up review, 2026-11-07). A different tree hash
# alone does not establish a different schema; these are the reasons the trees differ.
EQUIVALENT_EDITS = {
    "feca475a": "comment/docstring edits only",
    "c834fac0": "comment/docstring edits; 076 helper import paths moved (same behavior)",
    "4251e496": "038 scopes a catalog query to current_schema(); same result in a dedicated database",
}


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], check=True, capture_output=True, text=True).stdout


def release_tags() -> list[str]:
    return [t for t in _git("tag", "--list", "v*", "--sort=v:refname").split() if RELEASE_TAG.match(t)]


def head_revision(ref: str) -> str:
    """The single Alembic head in ``ref``'s migrations, from revision/down_revision assignments."""
    return _head_for_tree(_git("rev-parse", f"{ref}:{VERSIONS}").strip())


def _blobs(shas: list[str]) -> list[str]:
    """The contents of ``shas``, read through one ``git cat-file --batch`` process."""
    out = subprocess.run(
        ["git", "-C", str(REPO), "cat-file", "--batch"],
        input="".join(f"{sha}\n" for sha in shas).encode(),
        check=True,
        capture_output=True,
    ).stdout
    contents, pos = [], 0
    for _ in shas:
        header_end = out.index(b"\n", pos)
        size = int(out[pos:header_end].split()[2])
        contents.append(out[header_end + 1 : header_end + 1 + size].decode())
        pos = header_end + 1 + size + 1
    return contents


@functools.cache
def _head_for_tree(tree: str) -> str:
    """The head of one migration tree. Tags that share a tree share it, so each tree is read once."""
    entries = [line.split("\t", 1) for line in _git("ls-tree", tree).splitlines()]
    files = [(meta.split()[2], name) for meta, name in entries if name.endswith(".py")]
    revisions: dict[str, set[str]] = {}
    for source in _blobs([sha for sha, _ in files]):
        tree_ast = ast.parse(source)
        values = {}
        for node in tree_ast.body:
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                if node.targets[0].id in {"revision", "down_revision"}:
                    values[node.targets[0].id] = ast.literal_eval(node.value)
        down = values.get("down_revision")
        revisions[values["revision"]] = set(down if isinstance(down, (tuple, list)) else [down] if down else [])
    parents = set().union(*revisions.values())
    heads = sorted(set(revisions) - parents)
    if len(heads) != 1:
        raise ValueError(f"migration tree {tree[:10]} has {len(heads)} Alembic heads: {heads}")
    return heads[0]


def build() -> list[dict]:
    out = []
    for tag in release_tags():
        out.append(
            {
                "tag": tag,
                "commit": _git("rev-parse", f"{tag}^{{commit}}").strip(),
                "head": head_revision(tag),
                "migration_tree": _git("rev-parse", f"{tag}:{VERSIONS}").strip(),
            }
        )
    return out


def load() -> list[dict]:
    return json.loads(MAPPING.read_text())["releases"]


def current() -> list[dict]:
    """The recorded mapping plus any release tagged since it was written (so the matrix never lags).

    A recorded entry must still match Git: a released tag, its commit and its migration tree never
    change. ``test_release_mapping_matches_git`` holds that. Read from Git once per process (tags do
    not change during a run); each caller gets its own copy.
    """
    return copy.deepcopy(_current())


@functools.cache
def _current() -> list[dict]:
    recorded = load()
    known = {r["tag"] for r in recorded}
    extra = []
    for tag in release_tags():
        if tag not in known:
            extra.append(
                {
                    "tag": tag,
                    "commit": _git("rev-parse", f"{tag}^{{commit}}").strip(),
                    "head": head_revision(tag),
                    "migration_tree": _git("rev-parse", f"{tag}:{VERSIONS}").strip(),
                }
            )
    return recorded + extra


def recorded_against_git() -> list[str]:
    """Recorded entries Git no longer agrees with (empty when the record is true)."""
    problems = []
    tags = set(release_tags())
    for r in load():
        if r["tag"] not in tags:
            problems.append(f"{r['tag']} is recorded but not tagged in this clone")
            continue
        commit = _git("rev-parse", f"{r['tag']}^{{commit}}").strip()
        tree = _git("rev-parse", f"{r['tag']}:{VERSIONS}").strip()
        if (commit, tree) != (r["commit"], r["migration_tree"]):
            problems.append(f"{r['tag']} moved: {commit[:10]} {tree[:10]}")
    return problems


def distinct_trees(releases: list[dict]) -> list[dict]:
    """One release per migration tree (the earliest), the basic-case starting points."""
    seen: dict[str, dict] = {}
    for r in releases:
        seen.setdefault(r["migration_tree"], r)
    return list(seen.values())


def main(argv: list[str]) -> int:
    releases = build()
    payload = {
        "_about": "Release tag -> installed Alembic head and migration-tree fingerprint. "
        "Regenerate with `python -m tests.support.releases --write`.",
        "equivalent_edits": EQUIVALENT_EDITS,
        "releases": releases,
    }
    text = json.dumps(payload, indent=1) + "\n"
    if "--write" in argv:
        MAPPING.write_text(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
