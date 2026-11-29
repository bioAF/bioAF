"""backend-init's preparation of the declared mounts (plan 05C), run as root before any serving process starts.

Every path is opened without following links and changed through that descriptor (``/proc/self/fd/<n>`` handed to
the ACL tools, which run as argument arrays with no shell). Nothing is chowned recursively and nothing is opened up
to other users as a fallback: an unsupported filesystem, user-namespace mapping or ACL operation fails preparation
with a bounded reason naming the path.

Shared host handoffs (update requests and status, the TLS upload stage) keep their host operator owner and gain
named access and default ACLs for that operator and the service identity, with the owning group and other users
given nothing (update-status stays traversable for its public 0644 records). The access and default ACLs are replaced
whole, never merged, and must read back exactly as set: no other named entry survives. The mask grants the named users their
access, so mode bits read 0770 without granting the group anything. Each result is read back with getfacl and the
effective access is proved by a child running as each intended user before success is reported.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from typing import Callable, Protocol

SERVICE_UID = 65532
SERVICE_GID = 65532
ACL_TIMEOUT_SECONDS = 30
# The ACL entries every shared handoff directory carries, for access and as the default for new entries.
SHARED_SPEC = "u::rwx,u:{operator}:rwx,u:{service}:rwx,g::---,m::rwx,o::{others}"


class MountUnsafe(Exception):
    """A declared mount cannot be prepared safely (exit 73). The message names the path, never file content."""


class ToolMissing(Exception):
    """The ACL tools or their libraries are missing from the maintenance image (exit 70)."""


class AclTools(Protocol):
    def available(self) -> bool: ...
    def setfacl(self, fd: int, args: list[str]) -> None: ...
    def getfacl(self, fd: int) -> str: ...


Probe = Callable[[int, str, str], bool]


@dataclass(frozen=True)
class Shared:
    path: str
    others_traverse: bool = False


def _fd_path(fd: int) -> str:
    return f"/proc/self/fd/{fd}"


class SystemAclTools:
    """setfacl / getfacl from Debian's acl package, on an inherited descriptor."""

    def available(self) -> bool:
        return bool(shutil.which("setfacl") and shutil.which("getfacl"))

    def _run(self, argv: list[str], fd: int) -> str:
        try:
            done = subprocess.run(
                argv, pass_fds=(fd,), capture_output=True, text=True, timeout=ACL_TIMEOUT_SECONDS, check=False
            )
        except FileNotFoundError as exc:
            raise ToolMissing(f"{argv[0]} is not installed in the maintenance image") from exc
        except subprocess.TimeoutExpired:
            raise MountUnsafe(f"{argv[0]} did not finish") from None
        if done.returncode != 0:
            reason = (done.stderr.strip().splitlines() or ["failed"])[-1][:200]
            if "error while loading shared libraries" in reason:
                raise ToolMissing(f"{argv[0]} cannot run: {reason}")
            raise MountUnsafe(f"{argv[0]}: {reason}")
        return done.stdout

    def setfacl(self, fd: int, args: list[str]) -> None:
        self._run(["setfacl", *args, _fd_path(fd)], fd)

    def getfacl(self, fd: int) -> str:
        return self._run(["getfacl", "--omit-header", "--numeric", _fd_path(fd)], fd)


def system_probe(uid: int, path: str, access: str) -> bool:
    """Whether ``uid`` (with only its own group) really has ``access`` (read or write) at ``path``."""
    if access == "write":
        code = (
            "import os,sys,tempfile;fd,p=tempfile.mkstemp(dir=sys.argv[1],prefix='.bioaf-init-probe.');"
            "os.close(fd);os.unlink(p)"
        )
    elif os.path.isdir(path):
        code = "import os,sys;os.listdir(sys.argv[1])"
    else:
        code = "import sys;open(sys.argv[1],'rb').read(1)"
    gid = SERVICE_GID if uid == SERVICE_UID else os.stat(path).st_gid
    try:
        done = subprocess.run(
            ["python", "-I", "-c", code, path],
            user=uid,
            group=gid,
            extra_groups=[],
            capture_output=True,
            timeout=ACL_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _open_dir(path: str) -> int:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise MountUnsafe(f"{path} is not mounted") from None
    except OSError:
        raise MountUnsafe(f"{path} is a symbolic link or not a directory") from None
    return fd


def _entries(text: str) -> set[str]:
    out = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.add(line.replace("\t", ""))
    return out


def _required(operator: int, others: str) -> set[str]:
    base = {
        "user::rwx",
        f"user:{operator}:rwx",
        f"user:{SERVICE_UID}:rwx",
        "group::---",
        "mask::rwx",
        f"other::{others}",
    }
    return base | {f"default:{e}" for e in base}


def render_getfacl(operator: int, others: str) -> str:
    """What ``getfacl --omit-header --numeric`` prints for a correctly prepared handoff directory."""
    return "\n".join(sorted(_required(operator, others))) + "\n"


def prepare_shared(shared: list[Shared], *, operator_uid: int, tools: AclTools, probe: Probe) -> None:
    """Named access and default ACLs on each shared handoff directory, read back and proved per user."""
    if not tools.available():
        raise ToolMissing("setfacl/getfacl are not installed in the maintenance image")
    if operator_uid in (0, SERVICE_UID):
        raise MountUnsafe(f"the host operator cannot be UID {operator_uid}")
    fds = []
    try:
        for item in shared:  # every mount checked before any is changed
            fds.append(_open_dir(item.path))
        for item, fd in zip(shared, fds):
            others = "r-x" if item.others_traverse else "---"
            spec = SHARED_SPEC.format(operator=operator_uid, service=SERVICE_UID, others=others)
            try:
                # --set replaces the whole access and default ACL: a named entry already there for any other
                # user would otherwise keep its permissions and gain the widened mask's access.
                tools.setfacl(fd, ["--set", spec])
                tools.setfacl(fd, ["-d", "--set", spec])
                got = _entries(tools.getfacl(fd))
            except MountUnsafe as exc:
                raise MountUnsafe(f"{item.path}: ACLs could not be set ({exc})") from None
            wanted = _required(operator_uid, others)
            if got != wanted:
                raise MountUnsafe(
                    f"{item.path}: ACLs did not read back as set "
                    f"({len(wanted - got)} missing, {len(got - wanted)} unexpected entries)"
                )
            for uid in (operator_uid, SERVICE_UID):
                if not probe(uid, item.path, "write"):
                    raise MountUnsafe(f"{item.path}: UID {uid} cannot create entries there after preparation")
    finally:
        for fd in fds:
            os.close(fd)


def prepare_private_volume(path: str, *, chown: Callable[[int, int, int], None] = os.fchown) -> None:
    """A service-owned volume root (the GEO advisory reports): 65532:65532, 0700. Its contents are left alone."""
    fd = _open_dir(path)
    try:
        chown(fd, SERVICE_UID, SERVICE_GID)
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def prepare_operator_dir(path: str, owner: tuple[int, int]) -> None:
    """The recovery backups directory: the host operator's, 0700 (Docker creates a missing bind source as root)."""
    fd = _open_dir(path)
    try:
        info = os.fstat(fd)
        if (info.st_uid, info.st_gid) != owner:
            os.fchown(fd, *owner)
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def check_certificates(path: str, *, probe: Probe) -> None:
    """The served certificate is readable by the service identity; the private key beside it is not."""
    crt, key = os.path.join(path, "tls.crt"), os.path.join(path, "tls.key")
    if os.path.exists(crt) and not probe(SERVICE_UID, crt, "read"):
        raise MountUnsafe(f"{crt} is not readable by the service identity")
    if os.path.exists(key) and probe(SERVICE_UID, key, "read"):
        raise MountUnsafe(f"{key} is readable by the service identity; make it 0600 for the host operator")


def check_readable(path: str, *, probe: Probe) -> None:
    """A host-written read-only input (the TLS report directory) the service must traverse and read."""
    fd = _open_dir(path)
    os.close(fd)
    if not probe(SERVICE_UID, path, "read"):
        raise MountUnsafe(f"{path} is not readable by the service identity")


def make_private_file(path: str) -> None:
    """The host's docker/.env: kept with its owner, 0600 (it holds the keyring and other secrets)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise MountUnsafe(f"{path} is missing or a symbolic link") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise MountUnsafe(f"{path} is not a regular file")
        os.fchmod(fd, 0o600)
    except OSError as exc:
        # A read-only or foreign-owned file (EROFS, EPERM): the documented unsafe-mount failure, not a traceback.
        raise MountUnsafe(
            f"{path} cannot be made private ({errno.errorcode.get(exc.errno, type(exc).__name__)})"
        ) from None
    finally:
        os.close(fd)


def owner_of_file(path: str) -> tuple[int, int]:
    """The host operator: the owner of the mounted docker/.env, checked without following a link."""
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        raise MountUnsafe(f"{path} is not mounted") from None
    if not stat.S_ISREG(info.st_mode):
        raise MountUnsafe(f"{path} is not a regular file")
    return info.st_uid, info.st_gid
