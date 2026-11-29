"""The one keyring bootstrap (app/platform/keyring_file.py) shared by the host installer and backend-init.

The persisted BIOAF_ENCRYPTION_KEYS entry in the host's docker/.env is authoritative. Every preparation reads it
afresh under one lock, validates it and atomically refreshes the read-only projection the backend and gateway read.
A key is generated only for a fresh installation, a verified pre-encryption upgrade, or an explicit forced
regeneration; a previously keyed installation whose entry went missing fails and keeps its last projection.
"""

from __future__ import annotations

import base64
import multiprocessing
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.platform import keyring_file as kf

KEY_A = base64.urlsafe_b64encode(b"a" * 32).decode()
KEY_B = base64.urlsafe_b64encode(b"b" * 32).decode()
MODULE = Path(kf.__file__)


@pytest.fixture
def host(tmp_path):
    env = tmp_path / "docker" / ".env"
    env.parent.mkdir()
    keys = tmp_path / "keys"
    keys.mkdir()
    return env, keys


def _projection(keys: Path) -> str:
    return (keys / kf.PROJECTION_NAME).read_text()


# --- reading and validating ---------------------------------------------------------------------------------


def test_the_last_entry_wins_like_compose(host):
    env, _ = host
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_B}\nOTHER=1\nBIOAF_ENCRYPTION_KEYS={KEY_A}\n")
    assert kf.read_keyring(env) == KEY_A
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_A}\nBIOAF_ENCRYPTION_KEYS=\n")
    assert kf.read_keyring(env) is None
    env.write_text(f'# BIOAF_ENCRYPTION_KEYS={KEY_B}\nBIOAF_ENCRYPTION_KEYS="{KEY_A},{KEY_B}"\n')
    assert kf.read_keyring(env) == f"{KEY_A},{KEY_B}"


@pytest.mark.parametrize("raw", ["short", KEY_A[:-1] + "!", f"{KEY_A},", f"{KEY_A},,{KEY_B}", " "])
def test_an_invalid_ring_is_rejected_without_echoing_it(raw):
    with pytest.raises(kf.KeyringInvalid) as info:
        kf.validate(raw)
    assert KEY_A not in str(info.value)


def test_a_generated_key_is_a_fernet_key():
    from cryptography.fernet import Fernet

    key = kf.generate_key()
    assert kf.validate(key) == [key]
    Fernet(key.encode())


# --- projection ---------------------------------------------------------------------------------------------


def test_a_valid_ring_is_projected_privately_and_atomically(host):
    env, keys = host
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_A},{KEY_B}\n")
    outcome = kf.prepare(env, keys, may_generate=lambda: pytest.fail("no generation for a keyed install"))
    assert outcome == "projected"
    assert _projection(keys) == f"{KEY_A},{KEY_B}"
    assert stat.S_IMODE((keys / kf.PROJECTION_NAME).stat().st_mode) == 0o440
    assert stat.S_IMODE(keys.stat().st_mode) == 0o750
    assert not [p for p in keys.iterdir() if p.name != kf.PROJECTION_NAME]


def test_a_changed_ring_replaces_the_projection_and_never_rewrites_env(host):
    env, keys = host
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_A}\n")
    kf.prepare(env, keys, may_generate=lambda: False)
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_B},{KEY_A}\n")
    before = env.read_bytes()
    kf.prepare(env, keys, may_generate=lambda: False)
    assert _projection(keys) == f"{KEY_B},{KEY_A}"
    assert env.read_bytes() == before


def test_an_invalid_ring_keeps_the_last_valid_projection(host):
    env, keys = host
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_A}\n")
    kf.prepare(env, keys, may_generate=lambda: False)
    env.write_text("BIOAF_ENCRYPTION_KEYS=not-a-key\n")
    with pytest.raises(kf.KeyringInvalid):
        kf.prepare(env, keys, may_generate=lambda: True)
    assert _projection(keys) == KEY_A
    assert "not-a-key" in env.read_text()  # never repaired by regenerating


# --- generation ---------------------------------------------------------------------------------------------


def test_a_missing_entry_on_a_previously_keyed_install_fails_and_keeps_the_projection(host):
    env, keys = host
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_A}\n")
    kf.prepare(env, keys, may_generate=lambda: True)
    env.write_text("BIOAF_ENCRYPTION_KEYS=\n")
    with pytest.raises(kf.KeyringMissing):
        # Even when the caller's evidence would allow it: the marker says this install was keyed.
        kf.prepare(env, keys, may_generate=lambda: True)
    assert _projection(keys) == KEY_A
    assert kf.read_keyring(env) is None


def test_a_missing_entry_without_generation_evidence_fails(host):
    env, keys = host
    env.write_text("POSTGRES_USER=bioaf\n")
    with pytest.raises(kf.KeyringMissing):
        kf.prepare(env, keys, may_generate=lambda: False)
    assert not (keys / kf.PROJECTION_NAME).exists()
    assert "BIOAF_ENCRYPTION_KEYS" not in env.read_text()


def test_an_allowed_generation_appends_without_replacing_the_file_and_projects(host):
    env, keys = host
    env.write_text("POSTGRES_USER=bioaf\nBIOAF_ENCRYPTION_KEYS=\n")
    inode = env.stat().st_ino
    outcome = kf.prepare(env, keys, may_generate=lambda: True)
    assert outcome == "generated"
    assert env.stat().st_ino == inode
    key = kf.read_keyring(env)
    assert kf.validate(key) == [key]
    assert _projection(keys) == key
    assert env.read_text().startswith("POSTGRES_USER=bioaf\nBIOAF_ENCRYPTION_KEYS=\n")
    # A later preparation finds it and generates nothing more.
    assert kf.prepare(env, keys, may_generate=lambda: pytest.fail("generated twice")) == "projected"


def _race(env: str, keys: str, start: float) -> None:
    while time.time() < start:
        time.sleep(0.001)
    kf.prepare(Path(env), Path(keys), may_generate=lambda: True)


def test_concurrent_preparations_persist_exactly_one_key(host):
    env, keys = host
    env.write_text("POSTGRES_USER=bioaf\n")
    start = time.time() + 0.5
    ctx = multiprocessing.get_context("spawn")
    procs = [ctx.Process(target=_race, args=(str(env), str(keys), start)) for _ in range(6)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(30)
    assert [p.exitcode for p in procs] == [0] * 6
    lines = [line for line in env.read_text().splitlines() if line.startswith("BIOAF_ENCRYPTION_KEYS=")]
    assert len(lines) == 1
    assert _projection(keys) == lines[0].split("=", 1)[1]


def test_a_held_lock_bounds_the_wait(host):
    env, keys = host
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_A}\n")
    kf.default_state_dir(env).mkdir()
    with kf.KeyLock(kf.default_state_dir(env), timeout=1):
        t0 = time.monotonic()
        with pytest.raises(kf.KeyPersistFailed, match="lock"):
            kf.prepare(env, keys, may_generate=lambda: False, lock_timeout=0.3)
        assert time.monotonic() - t0 < 5


def test_a_symlinked_env_file_is_refused(host, tmp_path):
    env, keys = host
    real = tmp_path / "elsewhere.env"
    real.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_A}\n")
    env.symlink_to(real)
    with pytest.raises(kf.KeyPersistFailed):
        kf.prepare(env, keys, may_generate=lambda: False)


# --- the installer's selection (install.sh generate-env) -------------------------------------------------------


def test_selection_keeps_an_existing_ring_and_forced_regeneration_replaces_it(host):
    env, _ = host
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_A}\n")
    assert kf.select_for_env(env, force=False) == KEY_A
    forced = kf.select_for_env(env, force=True)
    assert forced != KEY_A and kf.validate(forced) == [forced]


def test_selection_generates_for_a_fresh_file_but_refuses_a_keyed_install_with_a_missing_entry(host):
    env, keys = host
    assert kf.validate(kf.select_for_env(env, force=False))  # no .env yet: a fresh installation
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_A}\n")
    kf.prepare(env, keys, may_generate=lambda: False)  # records that this install is keyed
    env.write_text("POSTGRES_USER=bioaf\n")
    with pytest.raises(kf.KeyringMissing):
        kf.select_for_env(env, force=False)
    assert kf.validate(kf.select_for_env(env, force=True))  # the operator's explicit --force still works


def test_an_existing_configuration_without_a_keyring_defers_to_backend_init(host):
    """Review round 1 (P1): only backend-init has the database evidence to tell a pre-encryption upgrade from a lost
    key, and installations older than the marker carry none, so an existing file never gets a key from here."""
    env, _ = host
    env.write_text("POSTGRES_USER=bioaf\nSECRET_KEY=x\n")
    assert kf.select_for_env(env, force=False) == ""
    assert "BIOAF_ENCRYPTION_KEYS" not in env.read_text()
    forced = kf.select_for_env(env, force=True)  # the operator's deliberate --force still replaces everything
    assert kf.validate(forced) == [forced]


# --- the command line the host uses ---------------------------------------------------------------------------


def _cli(*args, cwd=None):
    return subprocess.run([sys.executable, "-I", str(MODULE), *args], capture_output=True, text=True, cwd=cwd)


def test_the_host_command_runs_with_the_standard_library_alone(host):
    env, _ = host
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_A}\n")
    done = _cli("select", "--env-file", str(env))
    assert done.returncode == 0 and done.stdout.strip() == KEY_A
    done = _cli("select", "--env-file", str(env), "--force")
    assert done.returncode == 0 and done.stdout.strip() != KEY_A
    env.write_text("POSTGRES_USER=bioaf\n")
    kf.default_state_dir(env).mkdir()
    (kf.default_state_dir(env) / kf.MARKER_NAME).write_text("keyed\n")
    done = _cli("select", "--env-file", str(env))
    assert done.returncode == kf.EX_CONFIG
    assert "BIOAF_ENCRYPTION_KEYS" in done.stderr and KEY_A not in done.stderr + done.stdout
    (kf.default_state_dir(env) / kf.MARKER_NAME).unlink()
    done = _cli("select", "--env-file", str(env))  # never seen keyed: deferred, nothing printed to write
    assert done.returncode == 0 and done.stdout.strip() == "" and "backend-init" in done.stderr


def test_the_host_check_records_a_keyed_install_and_defers_an_unkeyed_one(host):
    env, _ = host
    env.write_text("POSTGRES_USER=bioaf\n")
    done = _cli("check", "--env-file", str(env))
    assert done.returncode == 0 and "backend-init" in done.stdout
    assert not (kf.default_state_dir(env) / kf.MARKER_NAME).exists()
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_A}\n")
    assert _cli("check", "--env-file", str(env)).returncode == 0
    assert (kf.default_state_dir(env) / kf.MARKER_NAME).exists()
    assert KEY_A not in (kf.default_state_dir(env) / kf.MARKER_NAME).read_text()
    env.write_text("POSTGRES_USER=bioaf\n")
    assert _cli("check", "--env-file", str(env)).returncode == kf.EX_CONFIG


def test_no_command_prints_a_key_it_did_not_select(host):
    env, keys = host
    env.write_text(f"BIOAF_ENCRYPTION_KEYS={KEY_A}\n")
    done = _cli("check", "--env-file", str(env))
    assert KEY_A not in done.stdout + done.stderr
    os.chmod(keys, 0o750)


# --- the retired entrypoint bootstrap's failure cases (tests/shell/test_entrypoint_bootstrap.bats) ---------------


def test_an_absent_env_file_never_yields_a_disposable_key(host):
    env, keys = host
    with pytest.raises(kf.KeyPersistFailed):
        kf.prepare(env, keys, may_generate=lambda: True)
    assert not env.exists() and not (keys / kf.PROJECTION_NAME).exists()


def test_a_read_only_env_file_fails_instead_of_half_upgrading(host):
    env, keys = host
    env.write_text("POSTGRES_USER=bioaf\n")
    env.chmod(0o444)
    if os.access(env, os.W_OK):
        pytest.skip("running as root: permission bits do not stop this writer")
    with pytest.raises(kf.KeyPersistFailed):
        kf.prepare(env, keys, may_generate=lambda: True)
    assert not (keys / kf.PROJECTION_NAME).exists()


def test_a_generated_key_never_lands_in_a_readable_file(host):
    """Review round 2 (P1): a legacy 0644 .env stayed 0644 after a key was appended, and a later settings
    rejection left it that way. The file is private before the key is written, whatever happens next."""
    env, keys = host
    env.write_text("POSTGRES_USER=bioaf\n")
    env.chmod(0o644)
    assert kf.prepare(env, keys, may_generate=lambda: True) == "generated"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_a_key_that_cannot_be_written_privately_is_a_persistence_failure(host, monkeypatch):
    """Review round 3: an fchmod or write error while appending a key is KeyPersistFailed (73), not a traceback."""
    import errno

    env, keys = host
    env.write_text("POSTGRES_USER=bioaf\n")

    def refuse(fd, mode):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(kf.os, "fchmod", refuse)
    with pytest.raises(kf.KeyPersistFailed):
        kf.prepare(env, keys, may_generate=lambda: True)
    assert kf.read_keyring(env) is None
