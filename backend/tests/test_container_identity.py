"""Serving images default to the non-root service identity; only declared build or maintenance stages run as root.

Plan 05: backend, notebook gateway, frontend and cellxgene serve as 65532:65532; notebooks keep 1000:100. These
tests read the recipes the release and Compose build (the final stage is what an image runs by default). The images
themselves are checked by the Build workflow, which runs each one and reads the effective process identity.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SERVICE_IDENTITY = "65532:65532"


def _stages(text: str) -> list[dict]:
    """Each stage's name and the instructions in it, in order."""
    stages: list[dict] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if m := re.match(r"FROM\s+(\S+)(?:\s+AS\s+(\S+))?", line):
            stages.append({"from": m.group(1), "name": (m.group(2) or "").lower(), "lines": []})
        elif stages:
            stages[-1]["lines"].append(line)
    return stages


def _user(stage: dict) -> str | None:
    users = [line.split(None, 1)[1] for line in stage["lines"] if line.startswith("USER ")]
    return users[-1] if users else None


def test_the_frontend_serves_as_the_service_identity():
    stages = _stages((REPO / "docker" / "Dockerfile.frontend").read_text())
    final = stages[-1]
    assert final["name"] == "runner"
    assert _user(final) == SERVICE_IDENTITY
    # Application files stay root-owned and read-only to the server; only the Next.js cache is its own.
    copies = [line for line in final["lines"] if line.startswith("COPY")]
    assert copies and not any("--chown" in line for line in copies)
    assert any(".next/cache" in line and "65532" in line for line in final["lines"] if line.startswith("RUN"))


def test_development_builds_a_separate_target_with_its_tools():
    stages = {s["name"]: s for s in _stages((REPO / "docker" / "Dockerfile.frontend").read_text())}
    assert "development" in stages
    dev = yaml.safe_load((REPO / "docker" / "docker-compose.dev.yml").read_text())["services"]["frontend"]
    assert dev["build"]["target"] == "development"
    assert dev["command"] == "npm run dev"
    # The production Compose builds the default (runner) target, never the development one.
    prod = yaml.safe_load((REPO / "docker" / "docker-compose.yml").read_text())["services"]["frontend"]
    assert "target" not in prod.get("build", {})


@pytest.mark.parametrize("dockerfile", ["Dockerfile.frontend"])
def test_no_serving_stage_ends_as_root(dockerfile):
    final = _stages((REPO / "docker" / dockerfile).read_text())[-1]
    assert _user(final) not in (None, "root", "0", "0:0")
