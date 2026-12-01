"""``python -m app.cli.check_settings``: the settings preflight the entrypoint and ./bioaf run.

Exit 0 for valid settings, 78 (EX_CONFIG) for rejected settings, anything else when the check itself
could not run. Real settings parsing in a fresh interpreter, an empty working directory, an environment
built from nothing, and outbound connections refused: no database or provider is touched.
"""

import secrets
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

BACKEND = Path(__file__).resolve().parents[1]
# Generated per run: strict credential admission (nov_sec plan 08) refuses any signing key or Fernet key published in
# the repository, including this file's earlier fixed sentinel.
SECRET = "SENTINEL-jwt-" + secrets.token_hex(24)
KEYRING = Fernet.generate_key().decode()
EX_CONFIG = 78

# Refuse every outbound connection, run the checker, then report which heavy clients it loaded.
RUNNER = """
import socket, sys
def _refuse(*a, **k):
    raise OSError("network blocked by test")
socket.socket.connect = _refuse
socket.create_connection = _refuse
{prelude}
from app.cli.check_settings import main
code = main()
loaded = sorted(m for m in ("app.database", "sqlalchemy.ext.asyncio", "google.cloud", "boto3", "kubernetes")
                if m in sys.modules)
print("LOADED=" + ",".join(loaded))
sys.exit(code)
"""


def _check(tmp_path: Path, env: dict[str, str], prelude: str = "") -> subprocess.CompletedProcess:
    base = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(BACKEND),
        "BIOAF_JWT_SECRET_KEY": SECRET,
        "BIOAF_ENCRYPTION_KEYS": KEYRING,
    }
    return subprocess.run(
        [sys.executable, "-c", RUNNER.format(prelude=prelude)],
        cwd=tmp_path,
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("env", [{}, {"BIOAF_COMPUTE_MODE": "typo"}, {"BIOAF_COMPUTE_MODE": "   "}])
def test_a_missing_or_invalid_mode_is_a_configuration_rejection(tmp_path, env):
    proc = _check(tmp_path, env)
    assert proc.returncode == EX_CONFIG
    assert "BIOAF_COMPUTE_MODE" in proc.stderr
    assert "local" in proc.stderr and "kubernetes" in proc.stderr
    assert "configuration" in proc.stderr
    # Not a database problem, and the shared checker prescribes no operation-specific recovery.
    for wrong in ("migrate", "maintenance", "database", "Traceback"):
        assert wrong not in proc.stderr
    assert SECRET not in proc.stderr + proc.stdout
    assert "LOADED=\n" in proc.stdout or proc.stdout.rstrip().endswith("LOADED=")


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("local", "local"),
        ("kubernetes", "kubernetes"),
        ("k8s", "kubernetes"),
        ("K8S", "kubernetes"),
        (" Kubernetes ", "kubernetes"),
        ("slurm", "slurm"),
    ],
)
def test_valid_settings_pass_and_report_the_canonical_mode(tmp_path, raw, canonical):
    proc = _check(tmp_path, {"BIOAF_COMPUTE_MODE": raw})
    assert proc.returncode == 0, proc.stderr
    assert f"compute mode {canonical}" in proc.stdout
    assert proc.stdout.rstrip().endswith("LOADED=")
    assert SECRET not in proc.stdout + proc.stderr


def test_another_rejected_setting_is_not_mislabeled_as_a_mode_failure(tmp_path):
    proc = _check(tmp_path, {"BIOAF_COMPUTE_MODE": "local", "BIOAF_JWT_EXPIRY_HOURS": "SENTINEL-not-a-number"})
    assert proc.returncode == EX_CONFIG
    assert "BIOAF_JWT_EXPIRY_HOURS" in proc.stderr
    assert "BIOAF_COMPUTE_MODE" not in proc.stderr
    assert "SENTINEL" not in proc.stderr


def test_a_check_that_cannot_run_is_distinguished_from_a_rejection(tmp_path):
    # The settings module cannot be imported at all: an inability to validate, not invalid settings.
    proc = _check(tmp_path, {"BIOAF_COMPUTE_MODE": "local"}, prelude="sys.modules['app.config'] = None")
    assert proc.returncode not in (0, EX_CONFIG)
    assert "could not" in proc.stderr
    assert "BIOAF_COMPUTE_MODE" not in proc.stderr


# --- The real entrypoint (app/launch.py, which replaced backend/entrypoint.sh) with the real checker --------
# The launcher runs the real checker; uvicorn is a recorder. The schema upgrade moved to backend-init (plan 05C),
# so the launcher's only calls are the check and the server.


def _entrypoint(tmp_path: Path, env: dict[str, str]) -> tuple[subprocess.CompletedProcess, list[str]]:
    bin_dir, work, calls = tmp_path / "bin", tmp_path / "work", tmp_path / "calls"
    bin_dir.mkdir()
    work.mkdir()
    (bin_dir / "uvicorn").write_text(f'#!/bin/sh\necho "uvicorn $*" >> "{calls}"\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    proc = subprocess.run(
        [sys.executable, "-m", "app.launch", "uvicorn", "app.main:app"],
        cwd=work,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "PYTHONPATH": str(BACKEND),
            "HOME": str(tmp_path),
            "BIOAF_ENCRYPTION_KEYS": KEYRING,
            "BIOAF_JWT_SECRET_KEY": SECRET,
            "BIOAF_UPGRADE_BACKUPS_DIR": str(tmp_path / "none"),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    return proc, calls.read_text().splitlines() if calls.exists() else []


def test_the_entrypoint_stops_on_a_missing_mode_before_the_upgrade_and_server(tmp_path):
    proc, calls = _entrypoint(tmp_path, {})
    assert proc.returncode == EX_CONFIG
    assert "BIOAF_COMPUTE_MODE is not set" in proc.stderr
    assert SECRET not in proc.stdout + proc.stderr
    assert calls == []


def test_the_entrypoint_accepts_a_normalized_mode_then_upgrades_and_serves(tmp_path):
    proc, calls = _entrypoint(tmp_path, {"BIOAF_COMPUTE_MODE": " K8S "})
    assert proc.returncode == 0, proc.stderr
    assert "compute mode kubernetes" in proc.stdout
    # The upgrade itself runs in backend-init before Compose starts the server (plan 05C).
    assert calls == ["uvicorn app.main:app"]
