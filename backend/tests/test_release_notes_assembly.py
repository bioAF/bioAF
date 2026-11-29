"""scripts/ci/assemble_release_section.py: the release workflow's changelog section.

Each pull request drops one entry under changes/unreleased/, and entries often share a heading: every Dependabot
entry is "### Dependencies". The section used to be the entries concatenated, so two such entries released together
repeated the heading, and markdownlint (MD024, siblings only) then failed every pull request on main.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci" / "assemble_release_section.py"
RELEASE = REPO / ".github" / "workflows" / "release.yml"


def _assemble(tmp_path: Path, entries: dict[str, str]) -> str:
    unreleased = tmp_path / "unreleased"
    unreleased.mkdir()
    (unreleased / "README.md").write_text("# Unreleased changes\n\n### Not an entry\n")
    for name, text in entries.items():
        (unreleased / name).write_text(text)
    done = subprocess.run(
        [sys.executable, str(SCRIPT), "v2026.12.0", str(unreleased)], capture_output=True, text=True, check=True
    )
    return done.stdout


def test_entries_that_share_a_heading_are_listed_under_it_once(tmp_path):
    section = _assemble(
        tmp_path,
        {
            "dependabot-213.md": "### Dependencies\n\n- Bump a from 1 to 2 (CI workflow actions).\n",
            "dependabot-215.md": "### Dependencies\n\n- Bump b from 3 to 4 (CI workflow actions).\n",
        },
    )
    assert section == (
        "## v2026.12.0\n\n"
        "### Dependencies\n\n"
        "- Bump a from 1 to 2 (CI workflow actions).\n"
        "- Bump b from 3 to 4 (CI workflow actions).\n\n"
    )


def test_headings_keep_first_appearance_order_and_unheaded_bullets_lead(tmp_path):
    section = _assemble(
        tmp_path,
        {
            "a-fix.md": "### Fixes\n\n- Fix one\n  across two lines.\n\n### Dependencies\n\n- Bump x.\n",
            "b-plain.md": "- A change with no heading.\n",
            "c-more.md": "### Dependencies\n\n- Bump y.\n\n### Fixes\n\n- Fix two.\n",
            "d-new.md": "### Pipeline runs\n\n- Add a tab.\n",
        },
    )
    assert section == (
        "## v2026.12.0\n\n"
        "- A change with no heading.\n\n"
        "### Fixes\n\n"
        "- Fix one\n  across two lines.\n"
        "- Fix two.\n\n"
        "### Dependencies\n\n"
        "- Bump x.\n"
        "- Bump y.\n\n"
        "### Pipeline runs\n\n"
        "- Add a tab.\n\n"
    )


def test_the_release_workflow_builds_its_section_with_the_script():
    steps = yaml.safe_load(RELEASE.read_text())["jobs"]["release"]["steps"]
    run = next(s for s in steps if s.get("name") == "Assemble changelog section")["run"]
    assert 'python3 scripts/ci/assemble_release_section.py "$TAG" changes/unreleased > /tmp/new_section.md' in run
    assert 'cat "$f"' not in run


def test_the_published_notes_repeat_no_heading_within_a_release():
    sections = (REPO / "RELEASE_NOTES.md").read_text().split("\n## ")
    for section in sections[1:]:
        headings = [line for line in section.splitlines() if line.startswith("### ")]
        assert len(headings) == len(set(headings)), section.splitlines()[0]
