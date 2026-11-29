"""BIOAF_ENCRYPTION_KEYS_FILE: the projected keyring wins over an inherited environment value (plan 05C).

Shared settings choose the key source before anything imports the encryption service, so the API, the notebook
gateway's overridden entrypoint and every CLI command read the same ring. A configured file that is unreadable,
empty or malformed fails closed (the settings check's EX_CONFIG) even when a valid environment value exists. With
no file configured, direct Docker use with the environment variable alone keeps working.
"""

from __future__ import annotations

import base64
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
KEY_A = base64.urlsafe_b64encode(b"a" * 32).decode()
KEY_B = base64.urlsafe_b64encode(b"b" * 32).decode()
PROBE = (
    "import logging, sys; logging.basicConfig(level=logging.INFO, stream=sys.stderr);"
    "from app.platform import encryption_service as e; from app.config import settings;"
    "print(settings.encryption_keys == {expect!r}); print(e.decrypt(e.encrypt('x')))"
)


def _run(tmp_path, *, env_keys=None, keys_file=None, code=None, args=None):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("BIOAF_ENCRYPTION_KEYS")}
    env.update(BIOAF_COMPUTE_MODE="local", BIOAF_INSTALL_METRICS_DISABLED="1", PYTHONPATH=str(BACKEND))
    if env_keys is not None:
        env["BIOAF_ENCRYPTION_KEYS"] = env_keys
    if keys_file is not None:
        env["BIOAF_ENCRYPTION_KEYS_FILE"] = str(keys_file)
    argv = [sys.executable, *(args or ["-c", code])]
    # cwd outside the backend so no .env there is read.
    return subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)


def test_a_configured_file_is_the_key_source(tmp_path):
    keys = tmp_path / "encryption-keys"
    keys.write_text(f"{KEY_A},{KEY_B}\n")
    done = _run(tmp_path, keys_file=keys, code=PROBE.format(expect=f"{KEY_A},{KEY_B}"))
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["True", "x"]


def test_the_file_wins_over_a_different_inherited_value_with_a_diagnostic_naming_no_key(tmp_path):
    keys = tmp_path / "encryption-keys"
    keys.write_text(KEY_A)
    done = _run(tmp_path, env_keys=KEY_B, keys_file=keys, code=PROBE.format(expect=KEY_A))
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["True", "x"]
    assert "BIOAF_ENCRYPTION_KEYS_FILE" in done.stderr
    assert KEY_A not in done.stderr and KEY_B not in done.stderr


def test_an_inherited_value_equal_to_the_file_is_not_reported(tmp_path):
    keys = tmp_path / "encryption-keys"
    keys.write_text(KEY_A)
    done = _run(tmp_path, env_keys=KEY_A, keys_file=keys, code=PROBE.format(expect=KEY_A))
    assert done.returncode == 0, done.stderr
    assert "differs" not in done.stderr


def test_environment_only_keys_still_work_without_a_file(tmp_path):
    done = _run(tmp_path, env_keys=KEY_B, code=PROBE.format(expect=KEY_B))
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["True", "x"]


def _write(path: Path, content: str | None) -> Path:
    if content is not None:
        path.write_text(content)
    return path


@pytest.mark.parametrize("content", [None, "", "\n", "not-a-key", f"{KEY_A},,{KEY_B}"], ids=repr)
def test_a_bad_configured_file_fails_the_settings_check_without_falling_back(tmp_path, content):
    keys = _write(tmp_path / "encryption-keys", content)
    done = _run(tmp_path, env_keys=KEY_B, keys_file=keys, args=["-m", "app.cli.check_settings"])
    assert done.returncode == 78, done.stdout + done.stderr
    assert "BIOAF_ENCRYPTION_KEYS_FILE" in done.stderr
    assert KEY_B not in done.stdout + done.stderr


def test_an_unreadable_configured_file_fails_closed(tmp_path):
    keys = _write(tmp_path / "encryption-keys", KEY_A)
    keys.chmod(0)
    if os.access(keys, os.R_OK):
        pytest.skip("running as root: permission bits do not stop this reader")
    done = _run(tmp_path, env_keys=KEY_B, keys_file=keys, args=["-m", "app.cli.check_settings"])
    assert done.returncode == 78
