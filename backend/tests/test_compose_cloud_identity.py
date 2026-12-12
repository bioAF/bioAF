"""Compose hands the optional bootstrap cloud identity to every process that reads settings (plan step 05).

backend-init, the backend and the notebook gateway share one settings environment, so they must receive the same
BIOAF_CLOUD_PROVIDER / BIOAF_AWS_ACCOUNT_ID / BIOAF_AWS_REGION. Unset on the host, each is empty, which settings
treat as absent: existing installations are unchanged.
"""

from pathlib import Path

import pytest
import yaml

from app.config import Settings

COMPOSE_FILE = Path(__file__).parent.parent.parent / "docker" / "docker-compose.yml"
IDENTITY = ("BIOAF_CLOUD_PROVIDER", "BIOAF_AWS_ACCOUNT_ID", "BIOAF_AWS_REGION")
SETTINGS_SERVICES = ("backend-init", "backend", "notebook-gateway")


@pytest.fixture(scope="module")
def services():
    return yaml.safe_load(COMPOSE_FILE.read_text())["services"]


@pytest.mark.parametrize("service", SETTINGS_SERVICES)
def test_each_settings_process_receives_the_optional_identity(services, service):
    env = services[service]["environment"]
    for name in IDENTITY:
        assert env[name] == f"${{{name}:-}}"


def test_the_three_processes_share_one_identity_environment(services):
    envs = [{k: services[s]["environment"][k] for k in IDENTITY} for s in SETTINGS_SERVICES]
    assert envs[0] == envs[1] == envs[2]


def test_unset_host_values_leave_settings_absent():
    loaded = Settings(  # type: ignore[call-arg]  # _env_file is a pydantic-settings init option
        _env_file=None, compute_mode="local", cloud_provider="", aws_account_id="", aws_region=""
    )
    assert (loaded.cloud_provider, loaded.aws_account_id, loaded.aws_region) == ("", "", "")
