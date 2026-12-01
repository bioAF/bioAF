"""backend-init's recovery-prepare operation (nov_sec plan 08B.3).

Offline keyring recovery projects a ring that still holds published readers. ``recovery-prepare`` refreshes the
projection and runs the recovery settings check (published readers allowed under an unpublished primary, no
signing key needed), and does nothing else: no mounts, no schema work. Ordinary operations keep strict admission.
"""

from __future__ import annotations

import re
import secrets
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app import maintenance as m
from app.platform.keyring_file import KeyringInvalid


@dataclass
class RecoverySteps:
    keys_error: Exception | None = None
    settings_rc: int = 0
    recovery_rc: int = 0
    calls: list = field(default_factory=list)

    def keys(self):
        self.calls.append("keys")
        if self.keys_error:
            raise self.keys_error

    def project_keys(self):
        self.calls.append("project-keys")
        if self.keys_error:
            raise self.keys_error

    def check_settings(self):
        self.calls.append("settings")
        return self.settings_rc

    def check_recovery_settings(self):
        self.calls.append("recovery-settings")
        return self.recovery_rc

    def mounts(self):
        self.calls.append("mounts")

    def schema(self, operation, target):
        self.calls.append(("schema", operation, target))
        return 0

    def read_record(self):
        return {}

    def code_head(self):
        return "155"

    def resolve(self, revision):
        return None


def test_recovery_prepare_projects_then_runs_only_the_recovery_check():
    steps = RecoverySteps()
    assert m.main(["recovery-prepare"], steps=steps) == 0
    assert steps.calls == ["keys", "recovery-settings"]


@pytest.mark.parametrize(("rc", "expected"), [(78, 78), (1, 70)])
def test_a_refused_or_unrunnable_recovery_check_stops_it(rc, expected):
    steps = RecoverySteps(recovery_rc=rc)
    assert m.main(["recovery-prepare"], steps=steps) == expected
    assert steps.calls == ["keys", "recovery-settings"]


def test_a_keyring_that_cannot_be_projected_stops_before_the_check():
    steps = RecoverySteps(keys_error=KeyringInvalid("bad"))
    assert m.main(["recovery-prepare"], steps=steps) == 78
    assert steps.calls == ["keys"]


def test_recovery_prepare_takes_no_arguments():
    steps = RecoverySteps()
    assert m.main(["recovery-prepare", "x"], steps=steps) == 64
    assert steps.calls == []


def test_ordinary_preparation_still_uses_the_strict_check():
    steps = RecoverySteps()
    assert m.main(["prepare"], steps=steps) == 0
    assert "recovery-settings" not in steps.calls and "settings" in steps.calls


def test_the_real_recovery_check_runs_the_settings_check_in_recovery_mode(monkeypatch):
    seen = {}

    def fake_run(argv, env, cwd):
        seen["argv"], seen["env"] = argv, env

        class Done:
            returncode = 0

        return Done()

    monkeypatch.setattr(m.subprocess, "run", fake_run)
    assert m.SystemSteps().check_recovery_settings() == 0
    assert seen["argv"][-3:] == ["-m", "app.cli.check_settings", "--recovery"]
    assert "BIOAF_ENCRYPTION_KEYS" not in seen["env"]
    assert seen["env"]["BIOAF_ENCRYPTION_KEYS_FILE"].endswith("encryption-keys")


# --- recovery-project: the projection recovery's read-only checks need, before anything changes ----------------------


def test_recovery_project_only_projects_the_existing_ring():
    steps = RecoverySteps()
    assert m.main(["recovery-project"], steps=steps) == 0
    assert steps.calls == ["project-keys"]


def test_recovery_project_reports_a_keyring_it_cannot_project():
    steps = RecoverySteps(keys_error=KeyringInvalid("bad"))
    assert m.main(["recovery-project"], steps=steps) == 78
    assert steps.calls == ["project-keys"]


def test_recovery_project_takes_no_arguments():
    steps = RecoverySteps()
    assert m.main(["recovery-project", "x"], steps=steps) == 64
    assert steps.calls == []


# The real operation, starting as an older installation does: valid keys in docker/.env, no projection at all.

BACKEND = Path(__file__).resolve().parents[1]
REPO = BACKEND.parent
PUBLISHED = re.search(r"BIOAF_ENCRYPTION_KEYS=(\S+)", (REPO / "docker/docker-compose.dev.yml").read_text()).group(1)


def _init_env(tmp_path: Path) -> dict[str, str]:
    # A key volume Compose has just created for backend-init: mounted, empty.
    (tmp_path / "keys").mkdir(exist_ok=True)
    return {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(BACKEND),
        "BIOAF_INIT_HOST_ENV": str(tmp_path / "host.env"),
        "BIOAF_INIT_KEYS_DIR": str(tmp_path / "keys"),
        "BIOAF_INIT_KEYRING_STATE": str(tmp_path / "state"),
    }


def _settings_load(tmp_path: Path, keys_file: Path) -> subprocess.CompletedProcess:
    """What the Work Node readiness checker does first: load settings from the projected keyring."""
    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(BACKEND),
        "BIOAF_COMPUTE_MODE": "local",
        "BIOAF_JWT_SECRET_KEY": secrets.token_hex(32),
        "BIOAF_ENCRYPTION_KEYS_FILE": str(keys_file),
    }
    return subprocess.run(
        [sys.executable, "-c", "import app.config"], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60
    )


def test_recovery_project_lets_settings_load_on_an_installation_without_a_projection(tmp_path):
    ring = f"{PUBLISHED},{Fernet.generate_key().decode()}"
    host_env = tmp_path / "host.env"
    host_env.write_text(f"POSTGRES_USER=bioaf\nBIOAF_ENCRYPTION_KEYS={ring}\n")
    host_env.chmod(0o600)
    projection = tmp_path / "keys" / "encryption-keys"

    assert _settings_load(tmp_path, projection).returncode != 0  # the reported failure: no projection yet

    done = subprocess.run(
        [sys.executable, "-m", "app.maintenance", "recovery-project"],
        cwd=tmp_path,
        env=_init_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert projection.read_text().strip() == ring  # the ring as it is: published readers and all
    assert host_env.read_text() == f"POSTGRES_USER=bioaf\nBIOAF_ENCRYPTION_KEYS={ring}\n"
    loaded = _settings_load(tmp_path, projection)
    assert loaded.returncode == 0, loaded.stderr
    for value in ring.split(","):
        assert value not in done.stdout + done.stderr


def test_recovery_project_never_generates_a_missing_keyring(tmp_path):
    host_env = tmp_path / "host.env"
    host_env.write_text("POSTGRES_USER=bioaf\n")
    host_env.chmod(0o600)
    done = subprocess.run(
        [sys.executable, "-m", "app.maintenance", "recovery-project"],
        cwd=tmp_path,
        env=_init_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode != 0
    assert host_env.read_text() == "POSTGRES_USER=bioaf\n"
    assert not (tmp_path / "keys" / "encryption-keys").exists()
