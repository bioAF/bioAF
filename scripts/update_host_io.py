"""Host-side file access for the update agent and ./bioaf at the backend boundary.

update-requests/ and update-status/ are mounted writable into the backend container, so every name,
payload and directory entry there is untrusted. This program is the one place the host reads a
trigger, publishes current.json and reads it back. The agent and ./bioaf load it into memory when
they start and run it as ``python3 -I -c "$source" <command> <repo> ...``; values travel as
arguments, never as generated code.

    read-trigger <repo> <name>          one line: "ok<TAB>version<TAB>upgrade_id" or "rejected<TAB>reason"
    write-status <repo> <key> <value>...  publish update-status/current.json (mode 0644)
    read-status <repo>                  the "status" of current.json; nothing unless it is a regular file
    record-agent-code <repo>            note which agent code is running (host-state/agent-code)
    agent-code-current <repo>           exit 0 when the recorded agent code matches the code on disk
    read-status-fields <repo>           "status<TAB>step<TAB>from_version<TAB>to_version" of current.json
                                        ("-" for a missing field; nothing unless a regular file)
    record-preparation <repo> <target> <from> <prepared|failed>
                                        record the one-time updater preparation (host-state, 0600)
    normalize-prepared-failure <repo>   rewrite an older updater's fixed error after a matching,
                                        successful preparation to the plain retry instruction
    clear-preparation <repo>            forget any preparation record
    write-diagnostics <repo> <key> <value>...
                                        publish the fixed SSH recovery diagnostics report

Writes are staged in host-state/: a directory outside every backend mount, owned by this user and
closed to group and other. The temporary file is created exclusively there, completed, set to 0644,
and renamed over the entry in update-status/ (a leaf symlink there is replaced, never followed).
There is no fallback to staging in the shared directory and no copy across filesystems.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import sys

TRIGGER_DIR = "update-requests"
STATUS_DIR = "update-status"
STATE_DIR = "host-state"
STATUS_FILE = "current.json"
AGENT_CODE = "agent-code"
AGENT_SOURCES = ("scripts/update-agent.sh", "scripts/update_host_io.py", "installer/host_prereqs.sh")

PREPARATION = "update-preparation.json"
# Fixed host operations the backend may request (plan 03B), and their fixed-schema reports.
OPERATIONS = {
    "ssh-recovery-diagnostics",
    "tls-install-uploaded",
    # Host maintenance (dec-sec step 00): a fresh host status, and who manages automatic updates. The
    # owner is part of the fixed name, so no value travels in the trigger.
    "host-os-status",
    "host-updates-by-bioaf",
    "host-updates-by-organization",
    # The host maintenance agent's public key, and enrollment from bioAF's offer (the agent pins the portal).
    "host-maintenance-keygen",
    "host-maintenance-enroll",
}
DIAGNOSTICS_FILE = "ssh-recovery-diagnostics.json"
DIAGNOSTIC_BOOLEANS = ("sshd_ok", "pubkey_auth", "guest_agent", "oslogin", "eic_package")
INSTANCE_ID = re.compile(r"[A-Za-z0-9-]{1,64}", re.ASCII)
PRINTABLE = re.compile(r"[ -~]{0,200}", re.ASCII)
# The plain instruction after a successful one-time preparation (plan 03A copy).
PREPARED_MESSAGE = (
    "The update helper is ready. bioAF and your work nodes are still running. Retry the update to continue."
)
# The fixed errors older updaters and agents record when the target's install hook refuses. Matching
# one only selects which status to rewrite; the host-owned preparation record is the authority.
LEGACY_FAILURE = re.compile(r"encryption key bootstrap failed|Update process exited with code [0-9]+", re.ASCII)
IDENT = re.compile(r"[a-z_]{1,64}", re.ASCII)

TRIGGER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,200}\.json", re.ASCII)
VERSION = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+", re.ASCII)
MAX_TRIGGER_BYTES = 64 * 1024
MAX_STATUS_BYTES = 1024 * 1024

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class Refused(Exception):
    """A fixed, printable reason: never contains untrusted input."""


def open_subdir(repo_fd: int, name: str, create: bool = False, private: bool = False) -> int:
    created = False
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=repo_fd)
            created = True
        except FileExistsError:
            pass
    try:
        fd = os.open(name, DIR_FLAGS, dir_fd=repo_fd)
    except OSError:
        raise Refused(f"{name}/ is missing, not a directory, or a symlink") from None
    if created:
        # Exact modes, whatever the caller's umask: the backend's reader (possibly another UID) must
        # traverse update-status/; host-state/ stays private.
        os.fchmod(fd, 0o700 if private else 0o755)
    if private:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid() or st.st_mode & 0o077:
            os.close(fd)
            raise Refused(f"{name}/ is not private to this user")
    return fd


def read_regular(dir_fd: int, name: str, limit: int) -> bytes:
    """Read one regular file opened without following links, checked on the same descriptor."""
    try:
        fd = os.open(name, READ_FLAGS, dir_fd=dir_fd)
    except OSError:
        raise Refused("unreadable, or a symlink") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refused("not a regular file")
        if st.st_size > limit:
            raise Refused("too large")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise Refused("too large")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def parse_trigger(raw: bytes) -> tuple[str, str]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("not JSON") from None
    if not isinstance(data, dict):
        raise Refused("not a JSON object")
    if "operation" in data:
        # A fixed host operation (plan 03B). Nothing but its name may travel with it.
        operation = data.get("operation")
        if set(data) - {"operation", "requested_at"} or not isinstance(operation, str) or operation not in OPERATIONS:
            raise Refused("unsupported operation")
        return "op", operation
    version = data.get("version")
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise Refused("missing or invalid version")
    upgrade_id = data.get("upgrade_id")
    if upgrade_id is not None and (
        isinstance(upgrade_id, bool) or not isinstance(upgrade_id, int) or not 0 < upgrade_id < 2**63
    ):
        raise Refused("invalid upgrade_id")
    requested_at = data.get("requested_at")
    if requested_at is not None and not isinstance(requested_at, str):
        raise Refused("invalid requested_at")
    # Other keys are ignored: they are never logged or passed on.
    return version, "" if upgrade_id is None else str(upgrade_id)


def read_trigger(repo_fd: int, name: str) -> str:
    try:
        if not TRIGGER_NAME.fullmatch(name):
            raise Refused("unsupported file name")
        dir_fd = open_subdir(repo_fd, TRIGGER_DIR)
        try:
            version, upgrade_id = parse_trigger(read_regular(dir_fd, name, MAX_TRIGGER_BYTES))
        finally:
            os.close(dir_fd)
    except Refused as reason:
        return f"rejected\t{reason}"
    if version == "op":
        return f"op\t{upgrade_id}\t-"
    return f"ok\t{version}\t{upgrade_id}"


def publish(repo_fd: int, dest_dir: str, dest: str, content: bytes) -> None:
    """Stage content privately, set 0644, then rename it over dest_dir/dest."""
    state_fd = open_subdir(repo_fd, STATE_DIR, create=True, private=True)
    try:
        dest_fd = open_subdir(repo_fd, dest_dir, create=True)
        try:
            tmp = f".{dest}.{secrets.token_hex(8)}"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=state_fd)
            published = False
            try:
                view = memoryview(content)
                while view:
                    view = view[os.write(fd, view) :]
                os.fsync(fd)
                os.fchmod(fd, 0o644)
                os.close(fd)
                fd = -1
                os.replace(tmp, dest, src_dir_fd=state_fd, dst_dir_fd=dest_fd)
                published = True
            finally:
                if fd >= 0:
                    os.close(fd)
                if not published:
                    try:
                        os.unlink(tmp, dir_fd=state_fd)
                    except OSError:
                        pass
        finally:
            os.close(dest_fd)
    finally:
        os.close(state_fd)


def write_status(repo_fd: int, pairs: list[str]) -> None:
    if len(pairs) % 2:
        raise Refused("write-status takes key value pairs")
    record = dict(zip(pairs[0::2], pairs[1::2]))
    publish(repo_fd, STATUS_DIR, STATUS_FILE, (json.dumps(record) + "\n").encode("utf-8"))


def read_status(repo_fd: int) -> str:
    try:
        dir_fd = open_subdir(repo_fd, STATUS_DIR)
        try:
            data = json.loads(read_regular(dir_fd, STATUS_FILE, MAX_STATUS_BYTES).decode("utf-8"))
        finally:
            os.close(dir_fd)
    except (Refused, UnicodeDecodeError, ValueError):
        return ""
    status = data.get("status") if isinstance(data, dict) else None
    return status if isinstance(status, str) and status.isidentifier() else ""


def _status_record(repo_fd: int) -> dict:
    try:
        dir_fd = open_subdir(repo_fd, STATUS_DIR)
        try:
            data = json.loads(read_regular(dir_fd, STATUS_FILE, MAX_STATUS_BYTES).decode("utf-8"))
        finally:
            os.close(dir_fd)
    except (Refused, UnicodeDecodeError, ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _field(record: dict, key: str, pattern: re.Pattern) -> str:
    value = record.get(key)
    return value if isinstance(value, str) and pattern.fullmatch(value) else ""


def read_status_fields(repo_fd: int) -> str:
    record = _status_record(repo_fd)
    if not record:
        return ""
    # "-" marks a missing or unsafe field, so a shell `read` never shifts the fields that follow.
    return "\t".join(
        value or "-"
        for value in (
            _field(record, "status", IDENT),
            _field(record, "step", IDENT),
            _field(record, "from_version", VERSION).lstrip("v"),
            _field(record, "to_version", VERSION).lstrip("v"),
        )
    )


def _write_private(repo_fd: int, name: str, content: bytes) -> None:
    """Write host-state/<name> at 0600 by an exclusive temporary file and a rename inside host-state."""
    state_fd = open_subdir(repo_fd, STATE_DIR, create=True, private=True)
    try:
        tmp = f".{name}.{secrets.token_hex(8)}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=state_fd)
        try:
            os.write(fd, content)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, name, src_dir_fd=state_fd, dst_dir_fd=state_fd)
    finally:
        os.close(state_fd)


def record_preparation(repo_fd: int, target: str, source: str, outcome: str) -> None:
    if not VERSION.fullmatch(target) or not VERSION.fullmatch(source):
        raise Refused("preparation versions must be release numbers")
    if outcome not in ("prepared", "failed"):
        raise Refused("preparation outcome must be prepared or failed")
    record = {"target": target.lstrip("v"), "from": source.lstrip("v"), "outcome": outcome}
    _write_private(repo_fd, PREPARATION, (json.dumps(record) + "\n").encode("ascii"))


def _read_preparation(repo_fd: int) -> dict:
    try:
        state_fd = open_subdir(repo_fd, STATE_DIR)
    except (Refused, OSError):
        return {}
    try:
        data = json.loads(read_regular(state_fd, PREPARATION, 4096).decode("ascii"))
    except (Refused, OSError, UnicodeDecodeError, ValueError):
        return {}
    finally:
        os.close(state_fd)
    return data if isinstance(data, dict) else {}


def clear_preparation(repo_fd: int) -> None:
    try:
        state_fd = open_subdir(repo_fd, STATE_DIR)
    except (Refused, OSError):
        return
    try:
        os.unlink(PREPARATION, dir_fd=state_fd)
    except FileNotFoundError:
        pass
    finally:
        os.close(state_fd)


def normalize_prepared_failure(repo_fd: int) -> bool:
    prepared = _read_preparation(repo_fd)
    if prepared.get("outcome") != "prepared":
        return False
    status = _status_record(repo_fd)
    if status.get("status") != "failed":
        return False
    if _field(status, "to_version", VERSION).lstrip("v") != prepared.get("target"):
        return False
    source = _field(status, "from_version", VERSION).lstrip("v")
    if source and source != prepared.get("from"):
        return False
    error = status.get("error")
    if not isinstance(error, str) or not LEGACY_FAILURE.fullmatch(error):
        return False
    updated = dict(status)
    updated["error"] = PREPARED_MESSAGE
    updated["step"] = "prepare_updater"
    publish(repo_fd, STATUS_DIR, STATUS_FILE, (json.dumps(updated) + "\n").encode("utf-8"))
    clear_preparation(repo_fd)
    return True


def write_diagnostics(repo_fd: int, pairs: list[str]) -> None:
    """Publish the fixed SSH recovery diagnostics report; unknown keys or bad values are refused."""
    from datetime import datetime, timezone

    if len(pairs) % 2:
        raise Refused("write-diagnostics takes key value pairs")
    fields = dict(zip(pairs[0::2], pairs[1::2]))
    allowed = {"instance_id", "provider", "authorized_keys_command", *DIAGNOSTIC_BOOLEANS}
    if set(fields) - allowed:
        raise Refused("unsupported diagnostics field")
    if not INSTANCE_ID.fullmatch(fields.get("instance_id", "")):
        raise Refused("invalid instance id")
    if fields.get("provider") not in ("gcp", "aws", "unknown"):
        raise Refused("invalid provider")
    report: dict = {"schema": 1, "instance_id": fields["instance_id"], "provider": fields["provider"]}
    for key in DIAGNOSTIC_BOOLEANS:
        value = fields.get(key, "false")
        if value not in ("true", "false"):
            raise Refused("diagnostics flags are true or false")
        report[key] = value == "true"
    command = fields.get("authorized_keys_command", "")
    if not PRINTABLE.fullmatch(command):
        raise Refused("invalid authorized keys command")
    report["authorized_keys_command"] = command
    report["generated_at"] = datetime.now(timezone.utc).isoformat()
    publish(repo_fd, STATUS_DIR, DIAGNOSTICS_FILE, (json.dumps(report) + "\n").encode("utf-8"))


MAINTENANCE_JOURNAL = "os-upgrade.json"
OPERATION_ID = re.compile(r"[A-Za-z0-9-]{1,64}", re.ASCII)


def maintenance_state(repo_fd: int) -> str:
    """The host maintenance journal (dec-sec step 00): none | completed | active <id> <phase> | damaged.

    An open journal means a maintenance operation owns the host: start, update, setup and the agent's
    own renewals wait. Anything unreadable counts as damaged, which blocks like an open journal.
    """
    try:
        os.stat(STATE_DIR, dir_fd=repo_fd, follow_symlinks=False)
    except FileNotFoundError:
        return "none"
    except OSError:
        return "damaged"
    try:
        state_fd = open_subdir(repo_fd, STATE_DIR)
    except Refused:
        return "damaged"
    try:
        try:
            os.stat(MAINTENANCE_JOURNAL, dir_fd=state_fd, follow_symlinks=False)
        except FileNotFoundError:
            return "none"
        raw = read_regular(state_fd, MAINTENANCE_JOURNAL, 64 * 1024)
    except (OSError, Refused):
        return "damaged"
    finally:
        os.close(state_fd)
    try:
        journal = json.loads(raw)
    except ValueError:
        return "damaged"
    if not isinstance(journal, dict):
        return "damaged"
    phase, operation = journal.get("phase"), journal.get("operation_id")
    if phase == "completed":
        return "completed"
    if not isinstance(operation, str) or not OPERATION_ID.fullmatch(operation):
        return "damaged"
    if not isinstance(phase, str) or not IDENT.fullmatch(phase):
        return "damaged"
    return f"active {operation} {phase}"


def agent_code(repo: str) -> str:
    digest = hashlib.sha256()
    for rel in AGENT_SOURCES:
        with open(os.path.join(repo, rel), "rb") as f:
            digest.update(hashlib.sha256(f.read()).digest())
    return digest.hexdigest()


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    command, repo, rest = argv[0], argv[1], argv[2:]
    try:
        repo_fd = os.open(repo, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        print("The bioAF directory could not be opened.", file=sys.stderr)
        return 1
    try:
        if command == "read-trigger" and len(rest) == 1:
            print(read_trigger(repo_fd, rest[0]))
        elif command == "write-status":
            write_status(repo_fd, rest)
        elif command == "read-status":
            print(read_status(repo_fd))
        elif command == "read-status-fields":
            print(read_status_fields(repo_fd))
        elif command == "record-preparation" and len(rest) == 3:
            record_preparation(repo_fd, *rest)
        elif command == "normalize-prepared-failure":
            if normalize_prepared_failure(repo_fd):
                print("normalized")
        elif command == "write-diagnostics":
            write_diagnostics(repo_fd, rest)
        elif command == "maintenance-state":
            print(maintenance_state(repo_fd))
        elif command == "clear-preparation":
            clear_preparation(repo_fd)
        elif command == "record-agent-code":
            publish(repo_fd, STATE_DIR, AGENT_CODE, agent_code(repo).encode("ascii"))
        elif command == "agent-code-current":
            state_fd = open_subdir(repo_fd, STATE_DIR)
            try:
                recorded = read_regular(state_fd, AGENT_CODE, 128).decode("ascii", "replace")
            finally:
                os.close(state_fd)
            return 0 if recorded == agent_code(repo) else 1
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except Refused as reason:
        print(f"Refused: {reason}.", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Failed: {error.strerror or 'operating system error'}.", file=sys.stderr)
        return 1
    finally:
        os.close(repo_fd)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
