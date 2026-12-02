"""Service images carry the notices their third-party contents require.

The frontend's production build compiles its dependencies into chunks and drops their license files, so the builder
generates THIRD_PARTY_NOTICES.txt from what npm ci installed (frontend/scripts/third-party-notices.js) and the runner
ships it. The backend's Terraform notice is covered in test_executable_inputs.py.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DOCKERFILE = (REPO / "docker" / "Dockerfile.frontend").read_text()


def _stage(name: str) -> str:
    match = re.search(rf"^FROM \S+ AS {name}\n(.*?)(?=^FROM |\Z)", DOCKERFILE, re.MULTILINE | re.DOTALL)
    assert match, f"Dockerfile.frontend has no {name} stage"
    return match.group(1)


def test_the_frontend_builder_generates_notices_from_its_installed_packages():
    builder = _stage("builder")
    generate = builder.find("RUN node scripts/third-party-notices.js /app /app/THIRD_PARTY_NOTICES.txt")
    assert generate != -1
    # After npm ci (the installed packages) and COPY . . (the script itself).
    assert builder.find("RUN npm ci") < generate
    assert builder.find("COPY . .") < generate


def test_the_frontend_image_ships_the_notices():
    runner = _stage("runner")
    assert "COPY --from=builder /app/THIRD_PARTY_NOTICES.txt ./THIRD_PARTY_NOTICES.txt" in runner


def test_the_build_context_keeps_the_notices_script():
    ignored = (REPO / "frontend" / ".dockerignore").read_text().split()
    assert not any(pattern.lstrip("/").startswith("scripts") for pattern in ignored)
