"""backend-init's mount preparation (app/maintenance_mounts.py): declared paths only, checked on descriptors.

Shared host handoff directories get named POSIX access and default ACLs for the host operator and the service
identity (65532), with the owning group and other users given nothing extra; the ACLs are read back and effective
access is proved as each intended user before preparation reports success. These tests drive the real decision
logic with a fake ACL tool and a fake access probe; tests/integration/maintenance_acl.sh proves the real setfacl,
getfacl and kernel behavior inside the maintenance image on Linux.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app import maintenance_mounts as mm

OPERATOR = 1234


class FakeTools:
    """Records ACL calls and answers getfacl with what was set (or a canned answer)."""

    def __init__(self, *, present=True, getfacl_override=None, fail_set=False):
        self.present, self.override, self.fail_set = present, getfacl_override, fail_set
        self.calls: list[list[str]] = []
        self.acls: dict[str, list[str]] = {}

    def available(self) -> bool:
        return self.present

    def setfacl(self, fd: int, args: list[str]) -> None:
        self.calls.append(["setfacl", *args, f"<fd {fd}>"])
        if self.fail_set:
            raise mm.MountUnsafe("setfacl: Operation not supported")
        self.acls[fd] = args[-1]

    def getfacl(self, fd: int) -> str:
        self.calls.append(["getfacl", f"<fd {fd}>"])
        if self.override is not None:
            return self.override
        return mm.render_getfacl(OPERATOR, "r-x" if "o::r-x" in self.acls[fd] else "---")


class FakeProbe:
    def __init__(self, deny: set[tuple[int, str, str]] | None = None):
        self.deny = deny or set()
        self.checked: list[tuple[int, str, str]] = []

    def __call__(self, uid: int, path: str, access: str) -> bool:
        self.checked.append((uid, Path(path).name, access))
        return (uid, Path(path).name, access) not in self.deny


@pytest.fixture
def tree(tmp_path):
    for name in ("update-requests", "update-status", "tls-upload"):
        (tmp_path / name).mkdir()
    return tmp_path


def _shared(tree):
    return [
        mm.Shared(str(tree / n), others_traverse=(n == "update-status"))
        for n in ("update-requests", "update-status", "tls-upload")
    ]


def test_shared_handoffs_get_named_access_and_default_acls_then_are_proved(tree):
    tools, probe = FakeTools(), FakeProbe()
    mm.prepare_shared(_shared(tree), operator_uid=OPERATOR, tools=tools, probe=probe)
    sets = [c for c in tools.calls if c[0] == "setfacl"]
    assert len(sets) == 6  # an access and a default ACL per directory
    for call in sets:
        spec = call[-2]
        assert f"u:{OPERATOR}:rwx" in spec and "u:65532:rwx" in spec and "g::---" in spec and "m::rwx" in spec
    assert any("-d" in c for c in sets)
    assert [c for c in tools.calls if c[0] == "getfacl"]  # read back
    for name in ("update-requests", "update-status", "tls-upload"):
        assert (OPERATOR, name, "write") in probe.checked and (mm.SERVICE_UID, name, "write") in probe.checked


def test_only_update_status_stays_traversable_by_other_users(tree):
    tools = FakeTools()
    mm.prepare_shared(_shared(tree), operator_uid=OPERATOR, tools=tools, probe=FakeProbe())
    specs = {c[-1]: c[-2] for c in tools.calls if c[0] == "setfacl" and "-d" not in c}
    assert sum("o::r-x" in s for s in specs.values()) == 1
    assert sum("o::---" in s for s in specs.values()) == 2


def test_missing_acl_tools_are_an_internal_failure_not_a_fallback(tree):
    with pytest.raises(mm.ToolMissing):
        mm.prepare_shared(_shared(tree), operator_uid=OPERATOR, tools=FakeTools(present=False), probe=FakeProbe())


def test_an_unsupported_acl_operation_fails_with_a_bounded_reason(tree):
    with pytest.raises(mm.MountUnsafe, match="update-requests"):
        mm.prepare_shared(_shared(tree), operator_uid=OPERATOR, tools=FakeTools(fail_set=True), probe=FakeProbe())


def test_acls_that_do_not_read_back_as_set_fail(tree):
    tools = FakeTools(getfacl_override="user::rwx\ngroup::r-x\nother::r-x\n")
    with pytest.raises(mm.MountUnsafe, match="read back"):
        mm.prepare_shared(_shared(tree), operator_uid=OPERATOR, tools=tools, probe=FakeProbe())


def test_effective_access_is_proved_for_each_intended_user(tree):
    probe = FakeProbe(deny={(mm.SERVICE_UID, "tls-upload", "write")})
    with pytest.raises(mm.MountUnsafe, match="tls-upload"):
        mm.prepare_shared(_shared(tree), operator_uid=OPERATOR, tools=FakeTools(), probe=probe)


def test_a_symlink_or_a_missing_mount_is_refused_before_any_change(tree, tmp_path):
    (tree / "update-requests").rmdir()
    (tree / "update-requests").symlink_to(tmp_path)
    tools = FakeTools()
    with pytest.raises(mm.MountUnsafe, match="update-requests"):
        mm.prepare_shared(_shared(tree), operator_uid=OPERATOR, tools=tools, probe=FakeProbe())
    assert tools.calls == []
    (tree / "update-requests").unlink()
    with pytest.raises(mm.MountUnsafe, match="update-requests"):
        mm.prepare_shared(_shared(tree), operator_uid=OPERATOR, tools=tools, probe=FakeProbe())


def test_the_service_owned_volume_is_private_to_the_service(tmp_path):
    volume = tmp_path / "advisories"
    volume.mkdir(mode=0o755)
    chowned = []
    mm.prepare_private_volume(str(volume), chown=lambda fd, uid, gid: chowned.append((uid, gid)))
    assert chowned == [(mm.SERVICE_UID, mm.SERVICE_UID)]
    assert oct(volume.stat().st_mode & 0o777) == "0o700"


def test_read_only_inputs_must_be_readable_by_the_service_and_the_private_key_must_not(tmp_path):
    certs = tmp_path / "certs"
    certs.mkdir()
    (certs / "tls.crt").write_text("crt")
    (certs / "tls.key").write_text("key")
    probe = FakeProbe(deny={(mm.SERVICE_UID, "tls.key", "read")})
    mm.check_certificates(str(certs), probe=probe)
    assert (mm.SERVICE_UID, "tls.crt", "read") in probe.checked

    def readable_key(uid, path, access):
        return True

    with pytest.raises(mm.MountUnsafe, match="tls.key"):
        mm.check_certificates(str(certs), probe=readable_key)


def test_getfacl_rendering_matches_the_contract():
    text = mm.render_getfacl(OPERATOR, "---")
    assert f"user:{OPERATOR}:rwx" in text and "user:65532:rwx" in text and "group::---" in text
    assert f"default:user:{OPERATOR}:rwx" in text and "default:mask::rwx" in text


# --- review round 1 (P1): preparation replaces the whole ACL and accepts nothing beyond the contract -----------


def test_the_complete_access_and_default_acls_are_replaced_not_merged(tree):
    tools = FakeTools()
    mm.prepare_shared(_shared(tree), operator_uid=OPERATOR, tools=tools, probe=FakeProbe())
    sets = [c[1:-1] for c in tools.calls if c[0] == "setfacl"]
    assert sets and all(args[0] == "--set" or args[:2] == ["-d", "--set"] for args in sets), sets
    assert not any("-m" in args for args in sets)


def test_an_entry_beyond_the_contract_fails_preparation(tree):
    # A pre-existing named entry for another UID would gain the widened mask's access (reproduced in review).
    extra = mm.render_getfacl(OPERATOR, "---") + "user:4321:r-x\ndefault:user:4321:r-x\n"
    with pytest.raises(mm.MountUnsafe, match="read back"):
        mm.prepare_shared(
            _shared(tree)[:1], operator_uid=OPERATOR, tools=FakeTools(getfacl_override=extra), probe=FakeProbe()
        )


def test_the_host_env_file_is_made_private_to_its_owner(tmp_path):
    env = tmp_path / ".env"
    env.write_text("BIOAF_ENCRYPTION_KEYS=x\n")
    env.chmod(0o664)
    mm.make_private_file(str(env))
    assert oct(env.stat().st_mode & 0o777) == "0o600"
    link = tmp_path / "link"
    link.symlink_to(env)
    with pytest.raises(mm.MountUnsafe):
        mm.make_private_file(str(link))


@pytest.mark.parametrize("err", [30, 1], ids=["EROFS", "EPERM"])
def test_a_host_env_that_cannot_be_made_private_is_unsafe_not_a_crash(tmp_path, monkeypatch, err):
    """Review round 3 (P2): an fchmod failure (read-only filesystem, not permitted) escaped as a traceback and
    exit 1 instead of the documented unsafe-mount failure (73)."""
    import os

    env = tmp_path / ".env"
    env.write_text("X=1\n")

    def refuse(fd, mode):
        raise OSError(err, os.strerror(err))

    monkeypatch.setattr(mm.os, "fchmod", refuse)
    with pytest.raises(mm.MountUnsafe, match="cannot be made private"):
        mm.make_private_file(str(env))
