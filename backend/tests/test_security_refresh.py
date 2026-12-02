"""Service images refresh distribution security updates on every build, not only when a cache layer expires.

The backend application stage runs `apt-get upgrade` and the frontend runner runs `apk upgrade`. Docker reuses a
RUN layer whose instruction and inputs are unchanged, so without a changing input a cached layer would ship the
packages of whenever it was first built. Each upgrade therefore consumes a SECURITY_REFRESH build argument, and
every build path (Build and Release workflows, Compose builds driven by ./bioaf) passes a value unique to that
build.
"""

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]


def _stage(dockerfile: str, name: str) -> list[str]:
    lines, inside = [], False
    for line in (REPO / "docker" / dockerfile).read_text().splitlines():
        if line.startswith("FROM "):
            inside = line.rstrip().endswith(f" AS {name}")
            continue
        if inside:
            lines.append(line)
    assert lines, f"{dockerfile} has no stage {name}"
    return lines


def _instructions(lines: list[str]) -> list[str]:
    """Join backslash continuations into whole instructions, dropping comments."""
    out, current = [], ""
    for line in lines:
        if not current and (not line.strip() or line.lstrip().startswith("#")):
            continue
        current += line.rstrip("\\").strip() + " "
        if not line.rstrip().endswith("\\"):
            out.append(current.strip())
            current = ""
    return out


@pytest.mark.parametrize(
    ("dockerfile", "stage", "upgrade"),
    [("Dockerfile.backend", "application", "apt-get upgrade"), ("Dockerfile.frontend", "runner", "apk upgrade")],
)
def test_each_upgrade_consumes_the_refresh_argument(dockerfile, stage, upgrade):
    instructions = _instructions(_stage(dockerfile, stage))
    upgrades = [i for i, text in enumerate(instructions) if text.startswith("RUN") and upgrade in text]
    assert upgrades, f"{dockerfile}:{stage} has no {upgrade}"
    declared = [i for i, text in enumerate(instructions) if re.fullmatch(r"ARG SECURITY_REFRESH(=\S*)?", text)]
    assert declared and declared[0] < upgrades[0], "ARG SECURITY_REFRESH must precede the upgrade"
    for i in upgrades:
        assert re.search(r"\$\{?SECURITY_REFRESH\b", instructions[i]), instructions[i]


def _image_steps(workflow: str):
    data = yaml.safe_load((REPO / ".github" / "workflows" / workflow).read_text())
    for job in data["jobs"].values():
        for step in job.get("steps", []):
            with_ = step.get("with") or {}
            if step.get("uses", "").startswith("docker/build-push-action@") and with_.get("file") in (
                "docker/Dockerfile.backend",
                "docker/Dockerfile.frontend",
            ):
                if with_.get("target") == "builder":
                    continue
                yield step


@pytest.mark.parametrize("workflow", ["build.yml", "release.yml"])
def test_workflow_image_builds_pass_a_per_run_refresh(workflow):
    steps = list(_image_steps(workflow))
    assert len(steps) == 3, [s.get("name") for s in steps]
    for step in steps:
        args = str(step["with"].get("build-args", ""))
        assert re.search(r"SECURITY_REFRESH=\$\{\{ github\.run_id \}\}-\$\{\{ github\.run_attempt \}\}", args), step[
            "name"
        ]


def test_compose_builds_take_the_refresh_from_the_environment():
    compose = yaml.safe_load((REPO / "docker" / "docker-compose.yml").read_text())
    built = {name: svc["build"] for name, svc in compose["services"].items() if "build" in svc}
    assert set(built) >= {"backend-init", "backend", "frontend"}
    for name in ("backend-init", "backend", "frontend"):
        assert built[name].get("args", {}).get("SECURITY_REFRESH") == "${BIOAF_SECURITY_REFRESH:-}", name
