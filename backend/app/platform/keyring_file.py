"""The one BIOAF_ENCRYPTION_KEYS bootstrap, shared by the host installer and backend-init (plan 05C).

Standard library only: the host runs this file directly (``python3 -I backend/app/platform/keyring_file.py``), with
no backend packages, and backend-init imports it. It never imports application settings.

Authority: the persisted ``BIOAF_ENCRYPTION_KEYS`` entry in the host's ``docker/.env`` (the last entry wins, as in
Compose). Every preparation reads it afresh under one lock, validates it and atomically refreshes the projection:
one key-only file (``encryption-keys``) that the backend and notebook gateway read through
``BIOAF_ENCRYPTION_KEYS_FILE``. The projection is a derived copy, never written back over ``.env``.

Generation happens on exactly three paths: a fresh installation, a verified upgrade from before encryption keys
existed (the caller supplies that evidence through ``may_generate``), and the operator's explicit
``install.sh generate-env --force`` (:func:`select_for_env` with ``force``). A previously keyed installation, one
whose keyring this code has seen (the state directory's marker), never gets a new key because its entry went
missing: preparation fails and the last projection stays for recovery. A generated key is appended to ``.env``
without replacing the file (a bind-mounted file keeps its inode). No key is ever printed except the one
:func:`select_for_env` hands the installer on stdout.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import errno
import fcntl
import hashlib
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

VARIABLE = "BIOAF_ENCRYPTION_KEYS"
PROJECTION_NAME = "encryption-keys"
MARKER_NAME = "initialized"
LOCK_NAME = "lock"
# The serving identity's group reads the projection; root (backend-init) owns it.
SERVICE_GID = 65532
PROJECTION_MODE = 0o440
PROJECTION_DIR_MODE = 0o750
EX_CONFIG = 78
EX_CANTCREAT = 73
FERNET_KEY_LENGTH = 44


class KeyringError(Exception):
    """A preparation failed; the message names no key."""

    exit_code = EX_CONFIG


class KeyringInvalid(KeyringError):
    """The persisted entry is present but not a valid keyring."""


class KeyringMissing(KeyringError):
    """No keyring is persisted and none may be generated here."""


class KeyPersistFailed(KeyringError):
    """The lock, the environment file or the projection could not be used safely."""

    exit_code = EX_CANTCREAT


def default_state_dir(env_path: Path) -> Path:
    """Where the host keeps the lock and marker: beside ``docker/.env`` (backend-init mounts it there too)."""
    return env_path.parent / ".bioaf-keyring"


def _read_env(env_path: Path) -> str:
    try:
        fd = os.open(env_path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise KeyPersistFailed(f"{env_path} cannot be read safely ({errno.errorcode.get(exc.errno, exc.errno)})")
    with os.fdopen(fd) as handle:
        return handle.read()


def read_keyring(env_path: Path) -> str | None:
    """The persisted keyring: the last ``BIOAF_ENCRYPTION_KEYS=`` line, unquoted; None when absent or blank."""
    value = None
    for line in _read_env(env_path).splitlines():
        stripped = line.strip()
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].lstrip()
        if not stripped.startswith(f"{VARIABLE}="):
            continue
        raw = stripped.split("=", 1)[1].strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = raw[1:-1].strip()
        value = raw
    return value or None


def validate(raw: str) -> list[str]:
    """The keys of a valid ring (first is the writer); KeyringInvalid otherwise. Never echoes the input."""
    keys = [k.strip() for k in raw.split(",")]
    if not keys or any(not k for k in keys):
        raise KeyringInvalid(f"{VARIABLE} must be one or more comma-separated Fernet keys with no empty entry")
    for index, key in enumerate(keys):
        try:
            ok = len(key) == FERNET_KEY_LENGTH and len(base64.urlsafe_b64decode(key.encode("ascii"))) == 32
        except (binascii.Error, ValueError, UnicodeEncodeError):
            ok = False
        if not ok:
            raise KeyringInvalid(f"{VARIABLE} entry {index} is not a urlsafe-base64 Fernet key of 32 bytes")
    return keys


# Keys published in this repository (development Compose and docs, shared test keyrings, test canaries), as the
# SHA-256 of their 32 decoded bytes, so any accepted spelling of the same key matches and no key is written here.
# A published key protects nothing: admission refuses it outside exact development (app/credential_admission.py)
# and keyring recovery retires it. Inventory: nov_sec plan 08B.1.
PUBLISHED_KEY_SHA256 = frozenset(
    {
        "e6a358f4258c0242253697cb73a7de94d8582fc32d7d6f625bfb050a28323ed9",  # dev Compose, docs, shared tests
        "cb1be2180562bd961df16a666522c9e470959100f51d8b7b750e13f4fe54a7e8",  # shared test keyring reader
        "4a58aa777fd510137d563e7a1c34f7d94762003b0095f3728efc80662b007414",  # historical upgrade matrix
        "3751db1480677f97521046b6496a6c9c62b80c8b07564b56187c18d6b006f78b",  # log redaction canary
        "d6ab13fdb70865a95bda8927537f2df832b5eb0ac7f7377af76586a7e40ef56e",  # log redaction canary
        "3ba3f5f43b92602683c19aee62a20342b084dd5971ddd33808d81a328879a547",  # keyring file tests (32 x "a")
        "bdb339768bc5e4fecbe55a442056919b2b325907d49bcbf3bf8de13781996a83",  # keyring file tests (32 x "b")
        "66687aadf862bd776c8fc18b8e9f8e20089714856ee233b3902a591d0d5f2925",  # OpenAPI export placeholder (32 zero bytes)
    }
)


def _key_bytes(key: str) -> bytes | None:
    try:
        raw = base64.urlsafe_b64decode(key.strip().encode("ascii"))
    except (binascii.Error, ValueError, UnicodeEncodeError):
        return None
    return raw if len(raw) == 32 else None


def is_fernet_key(key: str) -> bool:
    """True for a 44-character urlsafe-base64 encoding of 32 bytes (what Fernet accepts)."""
    return len(key) == FERNET_KEY_LENGTH and _key_bytes(key) is not None


def published_entries(keys: list[str]) -> list[int]:
    """The positions of keys published in this repository (compared by decoded key bytes, never by spelling)."""
    found = []
    for index, key in enumerate(keys):
        raw = _key_bytes(key)
        if raw is not None and hashlib.sha256(raw).hexdigest() in PUBLISHED_KEY_SHA256:
            found.append(index)
    return found


def generate_key() -> str:
    """A new Fernet key: urlsafe-base64 of 32 random bytes (the same primitive as Fernet.generate_key)."""
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


def _owner_of(path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return info.st_uid, info.st_gid


def _ensure_state_dir(state_dir: Path, env_path: Path) -> None:
    """The lock and marker directory, owned like ``.env`` so the host operator and root init can both lock it."""
    try:
        state_dir.mkdir(mode=0o700, exist_ok=True)
        info = os.stat(state_dir, follow_symlinks=False)
    except OSError as exc:
        raise KeyPersistFailed(f"the keyring state directory cannot be created ({type(exc).__name__})")
    if not os.path.isdir(state_dir) or os.path.islink(state_dir):
        raise KeyPersistFailed("the keyring state directory is not a directory")
    owner = _owner_of(env_path)
    if os.geteuid() == 0 and owner and (info.st_uid, info.st_gid) != owner:
        os.chown(state_dir, *owner, follow_symlinks=False)


class KeyLock:
    """An exclusive flock on the state directory's lock file, with a bounded wait."""

    def __init__(self, state_dir: Path, *, timeout: float = 30.0):
        self.path = state_dir / LOCK_NAME
        self.timeout = timeout
        self._fd: int | None = None

    def __enter__(self) -> "KeyLock":
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            raise KeyPersistFailed(f"the keyring lock cannot be opened ({type(exc).__name__})")
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise KeyPersistFailed("another preparation holds the keyring lock; retry when it finishes")
                time.sleep(0.05)
        owner = _owner_of(self.path.parent)
        if os.geteuid() == 0 and owner and _owner_of(self.path) != owner:
            os.fchown(fd, *owner)
        self._fd = fd
        return self

    def __exit__(self, *exc) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


def _project(keyring: str, keys_dir: Path) -> None:
    """Publish the keyring as ``keys_dir/encryption-keys`` by atomic rename (root:65532 0440 in a 0750 dir)."""
    try:
        if os.path.islink(keys_dir) or not keys_dir.is_dir():
            raise KeyPersistFailed("the key projection directory is missing or not a directory")
        if os.geteuid() == 0:
            os.chown(keys_dir, 0, SERVICE_GID, follow_symlinks=False)
        os.chmod(keys_dir, PROJECTION_DIR_MODE)
        fd, tmp = tempfile.mkstemp(dir=keys_dir, prefix=f".{PROJECTION_NAME}.")
        try:
            os.fchmod(fd, PROJECTION_MODE)
            if os.geteuid() == 0:
                os.fchown(fd, 0, SERVICE_GID)
            with os.fdopen(fd, "w") as handle:
                handle.write(keyring)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, keys_dir / PROJECTION_NAME)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except KeyPersistFailed:
        raise
    except OSError as exc:
        raise KeyPersistFailed(f"the key projection could not be written ({type(exc).__name__})")


def _append(env_path: Path, key: str) -> None:
    """Append a generated key to ``.env`` in place: the same inode, so a bind mount keeps seeing it."""
    block = (
        "\n"
        f"# Generated by bioAF on {datetime.now(timezone.utc).isoformat(timespec='seconds')} (ADR-047).\n"
        "# LOSING THIS VALUE LOSES THE DATA -- back it up separately from the database dumps.\n"
        f"{VARIABLE}={key}\n"
    )
    try:
        fd = os.open(env_path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
    except OSError as exc:
        raise KeyPersistFailed(f"{env_path} cannot be written safely ({type(exc).__name__})")
    try:
        # Private before the key is written: a legacy 0644 file must never hold it, even if a later step fails.
        os.fchmod(fd, 0o600)
        os.write(fd, block.encode("ascii"))
        os.fsync(fd)
    except OSError as exc:
        raise KeyPersistFailed(f"{env_path} could not be made private and written ({type(exc).__name__})") from None
    finally:
        os.close(fd)
    if read_keyring(env_path) != key:
        raise KeyPersistFailed(f"the generated key did not persist in {env_path}")


def _mark(state_dir: Path) -> None:
    marker = state_dir / MARKER_NAME
    if marker.exists():
        return
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(f"keyring first seen {datetime.now(timezone.utc).isoformat(timespec='seconds')}\n")
    owner = _owner_of(state_dir)
    if os.geteuid() == 0 and owner:
        os.chown(marker, *owner, follow_symlinks=False)


def was_keyed(state_dir: Path) -> bool:
    return (state_dir / MARKER_NAME).exists()


def prepare(
    env_path: Path,
    keys_dir: Path,
    *,
    may_generate: Callable[[], bool],
    state_dir: Path | None = None,
    lock_timeout: float = 30.0,
) -> str:
    """Read, validate and project the persisted keyring; generate one only when allowed. Returns what happened.

    ``may_generate`` is asked only when no keyring is persisted and this installation was never seen keyed: it is
    the caller's evidence of a fresh installation or a verified pre-encryption upgrade.
    """
    if os.path.islink(env_path):
        raise KeyPersistFailed(f"{env_path} is a symbolic link; refusing to read or write through it")
    state_dir = state_dir or default_state_dir(env_path)
    _ensure_state_dir(state_dir, env_path)
    with KeyLock(state_dir, timeout=lock_timeout):
        raw = read_keyring(env_path)
        if raw is not None:
            validate(raw)
            _project(raw, keys_dir)
            _mark(state_dir)
            return "projected"
        if was_keyed(state_dir):
            raise KeyringMissing(
                f"{VARIABLE} is missing from docker/.env, but this installation has had a keyring. A new key would "
                "make existing encrypted data unreadable; restore the entry from your key backup (ADR-047)."
            )
        if not may_generate():
            raise KeyringMissing(
                f"{VARIABLE} is missing from docker/.env and this is not a fresh installation or a verified upgrade "
                "from before encryption; restore the entry from your key backup (ADR-047)."
            )
        key = generate_key()
        _append(env_path, key)
        _project(key, keys_dir)
        _mark(state_dir)
        return "generated"


def select_for_env(env_path: Path, *, force: bool, state_dir: Path | None = None) -> str:
    """The keyring ``install.sh generate-env`` writes: the persisted one, a new one, a replacement, or none yet.

    A new key only for a fresh installation (no ``docker/.env`` at all) or under ``--force``, the operator's
    confirmation to replace every generated secret, the keyring included. An existing file without a keyring returns
    "" (written as an empty entry): only backend-init has the database evidence to tell an upgrade from before
    encryption from a lost key, and installations older than the marker carry no other record of having been keyed.
    """
    state_dir = state_dir or default_state_dir(env_path)
    if force:
        return generate_key()
    raw = read_keyring(env_path)
    if raw is not None:
        validate(raw)
        return raw
    if was_keyed(state_dir):
        raise KeyringMissing(
            f"{VARIABLE} is missing from docker/.env, but this installation has had a keyring; restore it from your "
            "key backup (ADR-047), or rerun with --force to replace every secret deliberately."
        )
    if env_path.exists() or env_path.is_symlink():
        return ""
    return generate_key()


def check_host(env_path: Path, *, state_dir: Path | None = None) -> str:
    """The host preparation hook (``install.sh ensure-encryption-key``): validate and record, never generate.

    A keyring missing from an installation never seen keyed is left to backend-init, which has the database
    evidence to tell a fresh installation or a pre-encryption upgrade from a lost entry.
    """
    state_dir = state_dir or default_state_dir(env_path)
    raw = read_keyring(env_path)
    if raw is None:
        if was_keyed(state_dir):
            raise KeyringMissing(
                f"{VARIABLE} is missing from docker/.env, but this installation has had a keyring; restore it from "
                "your key backup (ADR-047) before updating."
            )
        return "deferred"
    validate(raw)
    _ensure_state_dir(state_dir, env_path)
    with KeyLock(state_dir):
        _mark(state_dir)
    return "valid"


def _append_ring(env_path: Path, keys: list[str], note: str) -> None:
    """Persist a new ring as the last entry of ``.env`` (in place, same inode) and confirm it reads back."""
    block = (
        "\n"
        f"# {note} by ./bioaf recover-encryption-keys on {datetime.now(timezone.utc).isoformat(timespec='seconds')}.\n"
        "# The earlier BIOAF_ENCRYPTION_KEYS line is kept for history; this last one is the keyring.\n"
        f"{VARIABLE}={','.join(keys)}\n"
    )
    try:
        fd = os.open(env_path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
    except OSError as exc:
        raise KeyPersistFailed(f"{env_path} cannot be written safely ({type(exc).__name__})")
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, block.encode("ascii"))
        os.fsync(fd)
    except OSError as exc:
        raise KeyPersistFailed(f"{env_path} could not be made private and written ({type(exc).__name__})") from None
    finally:
        os.close(fd)
    if read_keyring(env_path) != ",".join(keys):
        raise KeyPersistFailed(f"the recovered keyring did not persist in {env_path}")


def _backup_ring(raw: str, backup_dir: Path) -> Path:
    """A private copy of the ring as found, for restores of database backups taken under its keys."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = backup_dir / f"bioaf_encryption_keyring_{stamp}.env"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise KeyPersistFailed(f"the keyring backup could not be created in {backup_dir} ({type(exc).__name__})")
    try:
        os.fchmod(fd, 0o600)
        os.write(
            fd,
            (
                "# BIOAF_ENCRYPTION_KEYS before keyring recovery. Keep it with the database backups taken before\n"
                f"# recovery: they can only be restored with these keys.\n{VARIABLE}={raw}\n"
            ).encode("ascii"),
        )
        os.fsync(fd)
    finally:
        os.close(fd)
    owner = _owner_of(backup_dir)
    if os.geteuid() == 0 and owner:
        os.chown(path, *owner, follow_symlinks=False)
    return path


def _persisted_ring(env_path: Path) -> list[str]:
    if os.path.islink(env_path):
        raise KeyPersistFailed(f"{env_path} is a symbolic link; refusing to read or write through it")
    raw = read_keyring(env_path)
    if raw is None:
        raise KeyringMissing(f"{VARIABLE} is missing from {env_path}; restore it from your key backup (ADR-047).")
    return validate(raw)


def recover_begin(env_path: Path, backup_dir: Path, *, state_dir: Path | None = None) -> str:
    """Keyring recovery, step one: back up the ring, then give it a fresh unpublished primary, keeping every reader.

    Refuses a ring with no published key (ordinary rotation applies). Idempotent: a ring whose primary is already
    unpublished is left as it is. Returns "prepended" or "primary already unpublished".
    """
    state_dir = state_dir or default_state_dir(env_path)
    _ensure_state_dir(state_dir, env_path)
    with KeyLock(state_dir):
        keys = _persisted_ring(env_path)
        if not published_entries(keys):
            raise KeyringInvalid(
                f"no {VARIABLE} entry is a published key, so there is nothing to recover; use "
                "./bioaf rotate-encryption-keys for an ordinary rotation"
            )
        _backup_ring(",".join(keys), backup_dir)
        if 0 not in published_entries(keys):
            return "primary already unpublished"
        primary = generate_key()
        while published_entries([primary]):  # pragma: no cover - a random key is never a published one
            primary = generate_key()
        _append_ring(env_path, [primary, *keys], "New primary prepended")
        return "prepended"


def recover_retire(env_path: Path, *, state_dir: Path | None = None) -> str:
    """Keyring recovery, last step: drop published readers, keeping unpublished entries in order.

    Only after the data was verified readable with the unpublished readers alone (the caller's step). Refuses a
    published primary. Returns "retired" or "nothing to retire".
    """
    state_dir = state_dir or default_state_dir(env_path)
    _ensure_state_dir(state_dir, env_path)
    with KeyLock(state_dir):
        keys = _persisted_ring(env_path)
        published = published_entries(keys)
        if 0 in published:
            raise KeyringInvalid(f"{VARIABLE} entry 0 (the primary writer) is a published key; run recover-begin first")
        if not published:
            return "nothing to retire"
        _append_ring(env_path, [k for i, k in enumerate(keys) if i not in published], "Published readers retired")
        return "retired"


def recover_status(env_path: Path) -> str:
    """The host's recovery phase probe: "published" while any ring entry is a published key, else "unpublished".

    Read-only, and never prints a key. ./bioaf recover-encryption-keys uses it (with its in-progress marker) to resume
    a recovery that stopped after the published readers were retired.
    """
    return "published" if published_entries(_persisted_ring(env_path)) else "unpublished"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="keyring_file.py", description="bioAF encryption keyring bootstrap")
    sub = parser.add_subparsers(dest="command", required=True)
    select = sub.add_parser("select", help="print the keyring install.sh generate-env writes")
    select.add_argument("--env-file", required=True, type=Path)
    select.add_argument("--force", action="store_true")
    check = sub.add_parser("check", help="validate docker/.env's keyring before an update (never generates)")
    check.add_argument("--env-file", required=True, type=Path)
    begin = sub.add_parser("recover-begin", help="back up the ring and prepend a fresh primary (keyring recovery)")
    begin.add_argument("--env-file", required=True, type=Path)
    begin.add_argument("--backup-dir", required=True, type=Path)
    retire = sub.add_parser("recover-retire", help="drop published readers once the data is verified")
    retire.add_argument("--env-file", required=True, type=Path)
    status = sub.add_parser("recover-status", help="print whether any ring entry is a published key (read-only)")
    status.add_argument("--env-file", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "recover-status":
            print(recover_status(args.env_file))
            return 0
        if args.command == "recover-begin":
            print(f"bioAF encryption keyring: {recover_begin(args.env_file, args.backup_dir)}.")
            return 0
        if args.command == "recover-retire":
            print(f"bioAF encryption keyring: {recover_retire(args.env_file)}.")
            return 0
        if args.command == "select":
            selected = select_for_env(args.env_file, force=args.force)
            if not selected:
                print(
                    f"{VARIABLE} is not set in the existing docker/.env; it is left empty for backend-init, which "
                    "generates one only for an upgrade from before encryption keys existed.",
                    file=sys.stderr,
                )
            print(selected)
            return 0
        outcome = check_host(args.env_file)
    except KeyringError as exc:
        print(f"bioAF encryption keyring: {exc}", file=sys.stderr)
        return exc.exit_code
    if outcome == "deferred":
        print(f"{VARIABLE} is not set yet; backend-init generates it only for a fresh install or a verified upgrade.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
