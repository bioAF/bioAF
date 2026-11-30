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


@pytest.mark.parametrize("dockerfile", ["Dockerfile.frontend", "Dockerfile.backend", "Dockerfile.cellxgene"])
def test_no_serving_stage_ends_as_root(dockerfile):
    final = _stages((REPO / "docker" / dockerfile).read_text())[-1]
    assert _user(final) not in (None, "root", "0", "0:0")


# --- backend: serving and maintenance targets (plan 05C) ---------------------------------------------------------

BACKEND_STAGES = {s["name"]: s for s in _stages((REPO / "docker" / "Dockerfile.backend").read_text())}
COMPOSE = yaml.safe_load((REPO / "docker" / "docker-compose.yml").read_text())["services"]


def test_the_backend_image_serves_as_the_service_identity_through_the_python_launcher():
    final = _stages((REPO / "docker" / "Dockerfile.backend").read_text())[-1]
    assert final["name"] == "serving"
    assert _user(final) == SERVICE_IDENTITY
    assert 'ENTRYPOINT ["python", "-m", "app.launch"]' in final["lines"]


def test_the_maintenance_target_is_separate_and_runs_root_only_when_invoked_as_root():
    maintenance = BACKEND_STAGES["maintenance"]
    assert maintenance["from"] == "application"
    assert _user(maintenance) == SERVICE_IDENTITY  # its own default is unprivileged
    assert 'ENTRYPOINT ["python", "-m", "app.maintenance"]' in maintenance["lines"]
    assert not any(line.startswith("CMD") for line in maintenance["lines"])
    assert any("acl" in line for line in maintenance["lines"] if line.startswith("RUN"))
    # The serving target never acquires the ACL tools.
    assert not any("acl" in line.split() for line in BACKEND_STAGES["serving"]["lines"] if line.startswith("RUN"))


def test_backend_init_is_the_only_root_service_and_runs_a_fixed_operation():
    init = COMPOSE["backend-init"]
    assert init["user"] == "0:0"
    assert init["command"] == ["bootstrap"]
    assert init["build"]["target"] == "maintenance"
    assert init["image"] == "ghcr.io/bioaf/bioaf-backend-init:${BIOAF_IMAGE_TAG:-latest}"
    assert COMPOSE["backend"]["image"] == "ghcr.io/bioaf/bioaf-backend:${BIOAF_IMAGE_TAG:-latest}"
    assert "ports" not in init and init.get("restart") == "no"
    sources = [v.split(":")[0] for v in init["volumes"]]
    assert not any("docker.sock" in s or s in ("/", "/host") for s in sources)
    for name, service in COMPOSE.items():
        if name != "backend-init":
            assert service.get("user") not in ("0", "0:0", "root"), name


@pytest.mark.parametrize("name", ["backend", "notebook-gateway"])
def test_serving_containers_wait_for_preparation_and_see_no_host_env_or_backups(name):
    service = COMPOSE[name]
    assert service["depends_on"]["backend-init"] == {"condition": "service_completed_successfully"}
    targets = [v.split(":")[1] for v in service.get("volumes", [])]
    assert "/host/.env" not in targets and "/app/backups" not in targets
    assert "bioaf-keys:/run/bioaf/keys:ro" in service["volumes"]
    assert service["environment"]["BIOAF_ENCRYPTION_KEYS_FILE"] == "/run/bioaf/keys/encryption-keys"


def test_the_gateway_mounts_only_the_keyring():
    assert COMPOSE["notebook-gateway"]["volumes"] == ["bioaf-keys:/run/bioaf/keys:ro"]


def test_the_api_writes_advisory_reports_to_their_own_volume():
    assert "advisory-reports:/var/lib/bioaf/advisories" in COMPOSE["backend"]["volumes"]


def test_cellxgene_serves_as_the_service_identity_with_its_own_home():
    final = _stages((REPO / "docker" / "Dockerfile.cellxgene").read_text())[-1]
    assert _user(final) == SERVICE_IDENTITY
    assert 'ENTRYPOINT ["cellxgene"]' in final["lines"]
    assert any("/home/cellxgene" in line and "65532" in line for line in final["lines"] if line.startswith("RUN"))


# --- development Compose (review round 1, P2) ---------------------------------------------------------------------

DEV = yaml.safe_load((REPO / "docker" / "docker-compose.dev.yml").read_text())["services"]


def test_development_has_an_explicit_migration_owner_the_backend_waits_for():
    migrate = DEV["backend-migrate"]
    assert migrate["command"] == ["python", "-m", "app.schema_upgrade", "run"]
    assert migrate["depends_on"]["postgres"] == {"condition": "service_healthy"}
    assert DEV["backend"]["depends_on"]["backend-migrate"] == {"condition": "service_completed_successfully"}
    # The backend's schema gate reads the record the migration wrote, so both see the same status directory.
    status = {v for v in migrate["volumes"] if v.endswith(":/app/update-status")}
    assert status and status <= set(DEV["backend"]["volumes"])
    assert any(v.endswith(":/app/alembic") for v in migrate["volumes"])


def test_the_serving_image_carries_service_owned_status_and_backup_paths_for_named_volumes():
    lines = [line for line in BACKEND_STAGES["serving"]["lines"] if line.startswith("RUN")]
    assert any("/app/update-status" in line and "65532" in line for line in lines)
    assert any("/app/backups" in line and "65532" in line and "0700" in line for line in lines)


def test_the_backend_image_builds_on_any_host_architecture():
    # The amd64 Terraform binary is verified by signature and hash, never executed during the build, so development
    # builds on arm64 hosts still work; the Build workflow executes it on amd64.
    terraform = next(
        s for s in _stages((REPO / "docker" / "Dockerfile.backend").read_text()) if s["name"] == "terraform"
    )
    assert not any("/out/terraform version" in line for line in terraform["lines"])


def test_development_gives_the_geo_advisory_its_service_owned_report_storage():
    """Review round 2 (P2): development mounted nothing at the advisory report directory, which the image did not
    carry either, so writing a report raised FileNotFoundError. As in production, a named volume holds the
    reports, and the image's service-owned 0700 directory gives a new volume that ownership."""
    from app.config import Settings

    reports = Settings.model_fields["geo_association_advisory_reports_dir"].default
    mounts = [v for v in DEV["backend"]["volumes"] if v.endswith(f":{reports}")]
    assert len(mounts) == 1
    name = mounts[0].split(":", 1)[0]
    assert "/" not in name  # a named volume, not a host path
    dev = yaml.safe_load((REPO / "docker" / "docker-compose.dev.yml").read_text())
    assert name in dev["volumes"]
    lines = [line for line in BACKEND_STAGES["serving"]["lines"] if line.startswith("RUN")]
    assert any(reports in line and "-o 65532 -g 65532 -m 0700" in line for line in lines)


def test_the_backend_serving_identity_has_a_user_name():
    """uid 65532 has no passwd entry, so the process's user name comes from the environment.

    asyncssh resolves the local user name (``getpass.getuser()``) for every connection, even with an explicit remote
    username, and fails without one: Work Node Stop's SSH save and reports then never run (seen live 2026-11-30:
    "Unknown local username: set one of LOGNAME, USER, LNAME, or USERNAME").
    """
    serving = next(s for s in _stages((REPO / "docker" / "Dockerfile.backend").read_text()) if s["name"] == "serving")
    env = " ".join(line for line in serving["lines"] if line.startswith("ENV "))
    assert re.search(r"\bUSER=bioaf\b", env) and re.search(r"\bLOGNAME=bioaf\b", env)


def test_the_build_checks_the_serving_user_name_in_a_real_container():
    build = yaml.safe_load((REPO / ".github" / "workflows" / "build.yml").read_text())
    runs = " ".join(step.get("run", "") for job in build["jobs"].values() for step in job.get("steps", []))
    assert "getpass.getuser()" in runs
