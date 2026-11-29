"""backend-init's fixed maintenance operations and exit contract (app/maintenance.py, plan 05C).

``python -m app.maintenance bootstrap|prepare|schema-upgrade|schema-downgrade <revision>`` and nothing else:
no arbitrary Python, shell, database URL or extra argument. Exit codes:

    64  unsupported operation, extra argument or invalid downgrade target (before any preparation)
    78  settings or key configuration rejected
    73  unsafe mounts, unsupported ACLs or failed key persistence
    70  a check could not run, ACL tools missing, or no reliable schema outcome could be recorded
     0  prepare succeeded; a schema operation reached its target; or bootstrap recorded a schema failure
     1  an explicit schema operation failed after safe preparation (its failure recorded)
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from app import maintenance as m
from app.maintenance_mounts import MountUnsafe, ToolMissing
from app.platform.keyring_file import KeyPersistFailed, KeyringInvalid, KeyringMissing

HEAD = "155"


@dataclass
class FakeSteps:
    keys_error: Exception | None = None
    settings_rc: int = 0
    mounts_error: Exception | None = None
    schema_rc: int = 0
    record: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)

    def keys(self):
        self.calls.append("keys")
        if self.keys_error:
            raise self.keys_error

    def check_settings(self):
        self.calls.append("settings")
        return self.settings_rc

    def mounts(self):
        self.calls.append("mounts")
        if self.mounts_error:
            raise self.mounts_error

    def schema(self, operation, target):
        self.calls.append(("schema", operation, target))
        return self.schema_rc

    def read_record(self):
        return self.record

    def code_head(self):
        return HEAD

    def resolve(self, revision):
        return {"base": "base", "076": "076", "07": "076"}.get(revision)


def _record(status, target=HEAD, started="2999-01-01T00:00:00+00:00"):
    return {"status": status, "target_revision": target, "started_at": started}


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["shell"],
        ["python", "-c", "x"],
        ["bootstrap", "extra"],
        ["prepare", "--database-url", "x"],
        ["schema-upgrade", "head"],
        ["schema-downgrade"],
        ["schema-downgrade", "a", "b"],
        ["schema-downgrade", "nope"],
        ["schema-downgrade", "076;rm -rf /"],
    ],
)
def test_anything_but_a_fixed_operation_is_refused_before_preparation(argv):
    steps = FakeSteps()
    assert m.main(argv, steps=steps) == 64
    assert steps.calls == []


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (KeyringInvalid("bad"), 78),
        (KeyringMissing("missing"), 78),
        (KeyPersistFailed("lock"), 73),
        (m.EvidenceUnavailable("db"), 70),
    ],
)
def test_key_preparation_failures_stop_everything_after_them(error, code):
    steps = FakeSteps(keys_error=error)
    assert m.main(["bootstrap"], steps=steps) == code
    assert steps.calls == ["keys"]


@pytest.mark.parametrize(("rc", "code"), [(78, 78), (1, 70), (-9, 70)])
def test_rejected_or_unrunnable_settings_stop_before_mounts(rc, code):
    steps = FakeSteps(settings_rc=rc)
    assert m.main(["schema-upgrade"], steps=steps) == code
    assert steps.calls == ["keys", "settings"]


@pytest.mark.parametrize(("error", "code"), [(MountUnsafe("x"), 73), (ToolMissing("setfacl"), 70)])
def test_mount_failures_stop_before_any_schema_work(error, code):
    steps = FakeSteps(mounts_error=error)
    assert m.main(["bootstrap"], steps=steps) == code
    assert steps.calls == ["keys", "settings", "mounts"]


def test_prepare_claims_no_schema_result():
    steps = FakeSteps()
    assert m.main(["prepare"], steps=steps) == 0
    assert steps.calls == ["keys", "settings", "mounts"]


def test_bootstrap_upgrades_and_succeeds():
    steps = FakeSteps(record=_record("completed"))
    assert m.main(["bootstrap"], steps=steps) == 0
    assert steps.calls[-1] == ("schema", "upgrade", "head")


def test_bootstrap_with_a_recorded_failure_exits_0_so_the_backend_serves_maintenance():
    steps = FakeSteps(schema_rc=1, record=_record("failed"))
    assert m.main(["bootstrap"], steps=steps) == 0


@pytest.mark.parametrize(
    "record",
    [
        {},
        _record("failed", target="154"),
        _record("failed", started="2000-01-01T00:00:00+00:00"),
        _record("in_progress"),
    ],
    ids=["no record", "another target", "an older attempt", "not settled"],
)
def test_bootstrap_without_a_reliable_failure_record_does_not_claim_a_schema_attempt(record):
    steps = FakeSteps(schema_rc=1, record=record)
    assert m.main(["bootstrap"], steps=steps) == 70


def test_an_explicit_upgrade_reports_its_recorded_failure_as_failure():
    assert m.main(["schema-upgrade"], steps=FakeSteps(schema_rc=1, record=_record("failed"))) == 1
    assert m.main(["schema-upgrade"], steps=FakeSteps(schema_rc=1, record={})) == 70
    assert m.main(["schema-upgrade"], steps=FakeSteps(record=_record("completed"))) == 0


def test_an_upgrade_that_exits_0_without_a_completed_record_is_not_success():
    assert m.main(["schema-upgrade"], steps=FakeSteps(schema_rc=0, record=_record("failed"))) == 70


def test_a_downgrade_targets_the_resolved_revision_and_checks_its_outcome():
    steps = FakeSteps(record=_record("completed", target="076"))
    assert m.main(["schema-downgrade", "07"], steps=steps) == 0
    assert steps.calls[-1] == ("schema", "downgrade", "076")
    failed = FakeSteps(schema_rc=1, record=_record("failed", target="076"))
    assert m.main(["schema-downgrade", "076"], steps=failed) == 1
    base = FakeSteps(record=_record("completed", target="base"))
    assert m.main(["schema-downgrade", "base"], steps=base) == 0


def test_the_real_resolver_uses_alembic_revision_syntax():
    real = m.SystemSteps()
    assert real.resolve("base") == "base"
    assert real.resolve("076") == "076"
    assert real.resolve("not-a-revision") is None
    assert real.resolve("head") is None  # downgrades name an explicit revision


def test_child_processes_read_the_projection_never_an_inherited_raw_keyring(monkeypatch):
    monkeypatch.setenv("BIOAF_ENCRYPTION_KEYS", "stale")
    env = m.child_environment()
    assert "BIOAF_ENCRYPTION_KEYS" not in env
    assert env["BIOAF_ENCRYPTION_KEYS_FILE"] == str(m.KEYS_DIR / "encryption-keys")


def test_the_host_env_is_private_before_any_key_work_even_when_it_fails(tmp_path, monkeypatch):
    """Review round 2 (P1): .env was tightened only in the mounts step, after keys and settings, so a
    rejected settings check left a legacy 0644 file (holding the keyring) readable to every UID."""
    import stat

    from app.platform import keyring_file

    env = tmp_path / ".env"
    env.write_text("POSTGRES_USER=bioaf\n")
    env.chmod(0o644)
    monkeypatch.setattr(m, "HOST_ENV", env)
    seen = {}

    def fake_prepare(path, *a, **k):
        seen["mode"] = stat.S_IMODE(path.stat().st_mode)
        raise keyring_file.KeyringMissing("missing")

    monkeypatch.setattr(keyring_file, "prepare", fake_prepare)
    with pytest.raises(keyring_file.KeyringMissing):
        m.SystemSteps().keys()
    assert seen["mode"] == 0o600
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_an_unsafe_host_env_stops_init_before_any_key_work():
    from app.maintenance_mounts import MountUnsafe

    class Unsafe(FakeSteps):
        def keys(self):
            raise MountUnsafe("/host/.env is missing or a symbolic link")

    steps = Unsafe(record=_record("completed"))
    assert m.main(["prepare"], steps=steps) == m.EX_CANTCREAT


def test_a_read_only_host_env_exits_with_the_unsafe_mount_code(tmp_path, monkeypatch):
    """Review round 3 (P2): through the real keys step, an EROFS from fchmod exits 73, not a traceback."""
    import errno

    from app import maintenance_mounts as mm

    env = tmp_path / ".env"
    env.write_text("X=1\n")
    monkeypatch.setattr(m, "HOST_ENV", env)

    def refuse(fd, mode):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(mm.os, "fchmod", refuse)

    class RealKeys(FakeSteps):
        keys = m.SystemSteps.keys

    assert m.main(["prepare"], steps=RealKeys(record=_record("completed"))) == m.EX_CANTCREAT
