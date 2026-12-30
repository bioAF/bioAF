"""The node-side copy wrapper and its operation records (step 11, stage 6 "Recovering a disconnected copy").

A Stop's copy command (the directory sync, or one file's copy) is never run bare. It runs under one shared
wrapper, sent over SSH with each command so existing nodes need no image change, run by the image's own
``/usr/bin/python3`` as ``bioaf-sync``:

- an operation record is created exclusively before anything starts (a second start of the same operation
  is refused), in a private, owner-checked directory under the sync account's home, outside user outputs;
- the copy runs in its own process group; a watchdog detached from the SSH channel enforces the timeout
  itself, terminates the whole group, then kills what remains, and records the outcome;
- the client side reports ``started``, then waits for the record and exits with the copy's status (124 on a
  timeout).

Records hold only the operation ID, boot ID, child PID, start time and the exit status or timeout: never
paths, credentials or command output. A record from another boot, a missing or forged record, or one still
running says nothing about whether a storage request can still land; correctness never depends on it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from app.platform.shell_args import shell_join

RECORD_DIR = "/home/bioaf-sync/.bioaf-ops"
NODE_PYTHON = "/usr/bin/python3"
COPY_TIMEOUT = 300
TERMINATE_GRACE = 5

EXIT_TIMEOUT = 124
EXIT_DUPLICATE = 70
EXIT_UNSAFE_RECORDS = 71
# The client could not learn the outcome within its bound (the watchdog disappeared): unresolved.
EXIT_UNRESOLVED = 75

_WRAPPER = r"""
import json, os, signal, stat, subprocess, sys, time
record_dir, op, timeout, grace, command = sys.argv[1], sys.argv[2], float(sys.argv[3]), float(sys.argv[4]), sys.argv[5]
try:
    os.mkdir(record_dir, 0o700)
except FileExistsError:
    pass
st = os.lstat(record_dir)
if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
    sys.exit(71)
os.chmod(record_dir, 0o700)
path = os.path.join(record_dir, op + ".json")
try:
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
except FileExistsError:
    sys.exit(70)
try:
    boot = open("/proc/sys/kernel/random/boot_id").read().strip()
except OSError:
    boot = "unknown"
record = {"operation": op, "boot": boot, "started": time.time()}
def write(rec):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(rec, f)
    os.replace(tmp, path)
r, w = os.pipe()
if os.fork() == 0:
    os.close(r)
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    child = subprocess.Popen(["bash", "-c", command], stdin=null, stdout=null, stderr=null, start_new_session=True)
    record["pid"] = child.pid
    write(record)
    os.write(w, b"1")
    os.close(w)
    try:
        code = child.wait(timeout=timeout)
        record["exit"] = code if code >= 0 else 128 - code
    except subprocess.TimeoutExpired:
        record["timeout"] = True
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        # The leader is never reaped before the group is killed: until it is, its group ID cannot be reused,
        # so the SIGKILL below reaches only what this copy started. Its exit is only looked at (WNOWAIT).
        end = time.time() + grace
        while time.time() < end:
            if not hasattr(os, "waitid"):  # no non-reaping wait here: the grace is simply waited out
                time.sleep(max(0.0, end - time.time()))
                break
            try:
                if os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                    break
            except ChildProcessError:
                break
            time.sleep(0.05)
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # nothing left but the unreaped leader (some kernels answer EPERM for that)
        child.wait()
    write(record)
    os._exit(0)
os.close(w)
os.read(r, 1)
os.close(r)
sys.stdout.write("started\n")
sys.stdout.flush()
# Bounded: the watchdog records an outcome within its timeout and grace; past that (it disappeared) the
# outcome is unknown, never waited on forever.
deadline = time.time() + timeout + grace + 30
while time.time() < deadline:
    try:
        with open(path) as f:
            current = json.load(f)
    except (OSError, ValueError):
        current = {}
    if current.get("timeout"):
        # Explicit evidence of the watchdog's timeout: an ordinary exit status of 124 is never read as one.
        sys.stdout.write("timeout\n")
        sys.stdout.flush()
        sys.exit(124)
    if "exit" in current:
        sys.exit(min(int(current["exit"]), 255))
    time.sleep(0.2)
sys.exit(75)
"""

_PROBE = r"""
import os, sys
record_dir, op = sys.argv[1], sys.argv[2]
try:
    boot = open("/proc/sys/kernel/random/boot_id").read().strip()
except OSError:
    boot = "unknown"
sys.stdout.write(boot + "\n")
try:
    fd = os.open(os.path.join(record_dir, op + ".json"), os.O_RDONLY | os.O_NOFOLLOW)
except OSError:
    sys.exit(0)
with os.fdopen(fd) as f:
    sys.stdout.write(f.read(4096))
"""


def wrapped_command(
    copy: str,
    *,
    operation_id: str,
    timeout: float = COPY_TIMEOUT,
    grace: float = TERMINATE_GRACE,
    record_dir: str = RECORD_DIR,
    python: str = NODE_PYTHON,
) -> str:
    """``copy`` (one shell command) run under the wrapper as operation ``operation_id``."""
    if not operation_id or not all(c.isalnum() or c == "-" for c in operation_id):
        raise ValueError("an operation ID is alphanumeric")
    return shell_join([python, "-I", "-c", _WRAPPER, record_dir, operation_id, str(timeout), str(grace), copy])


def probe_command(operation_id: str, *, record_dir: str = RECORD_DIR, python: str = NODE_PYTHON) -> str:
    """Print the node's boot ID, then the operation's record (if any)."""
    return shell_join([python, "-I", "-c", _PROBE, record_dir, operation_id])


@dataclass(frozen=True)
class RecordState:
    """What an operation record says: exited (``exit``), timeout, running, or unknown."""

    state: str
    exit: int | None = None


def read_record(raw: bytes, *, operation_id: str, boot: str) -> RecordState:
    """Interpret a record read back from the node. A record from another boot, another operation, or one
    that cannot be parsed is ``unknown``."""
    try:
        record = json.loads(raw.decode() or "null")
    except (UnicodeDecodeError, ValueError):
        return RecordState("unknown")
    if not isinstance(record, dict) or record.get("operation") != operation_id or record.get("boot") != boot:
        return RecordState("unknown")
    if record.get("timeout") is True:
        return RecordState("timeout")
    if isinstance(record.get("exit"), int):
        return RecordState("exited", record["exit"])
    return RecordState("running")


def parse_probe(out: bytes, *, operation_id: str, expected_boot: str | None) -> RecordState:
    """The probe's output as a RecordState (the boot must be the one the operation started under)."""
    boot, _, raw = out.partition(b"\n")
    current = boot.decode(errors="replace").strip()
    if expected_boot is not None and current != expected_boot:
        return RecordState("unknown")
    return read_record(raw, operation_id=operation_id, boot=current)
