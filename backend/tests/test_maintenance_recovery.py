"""backend-init's recovery-prepare operation (nov_sec plan 08B.3).

Offline keyring recovery projects a ring that still holds published readers. ``recovery-prepare`` refreshes the
projection and runs the recovery settings check (published readers allowed under an unpublished primary, no
signing key needed), and does nothing else: no mounts, no schema work. Ordinary operations keep strict admission.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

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
