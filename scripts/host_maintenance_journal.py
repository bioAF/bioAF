"""The host maintenance journal (dec-sec step 00): ``host-state/os-upgrade.json``.

Run by ``./bioaf host-os step ...`` as ``python3 -I scripts/host_maintenance_journal.py <command> <host-state> ...``.
The journal survives reboots and lost sessions; while it is open nothing else starts, updates or rebuilds
bioAF (``./bioaf`` interlocks). Writes are atomic (temporary file, fsync, rename, mode 0600 in the 0700
host-state directory). It holds no secrets: operation identity, phase, stages, pinned release and runtime
identities, recovery references and prior service state.

Commands:
  begin <operation> <kind> <target> <stages-csv>   open a journal; refused if another one is open
  get                                               print the journal as JSON (exit 1 if none)
  set <operation> <field> <value>                   set one allowlisted field (phase must be a known phase)
  record <operation> <field> <json>                 set one allowlisted structured field
  close <operation>                                 mark completed (keeps the file for evidence)
  discard <operation>                               remove a journal whose operation never changed the host
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import tempfile

JOURNAL = "os-upgrade.json"
KINDS = ("os_upgrade", "pending_maintenance", "restore")
PHASES = (
    "requested",
    "preflight",
    "notice",
    "draining",
    "quiescing",
    "bundling",
    "snapshotting",
    "recovery_verified",
    "prereq_updating",
    "prereq_rebooting",
    "upgrading",
    "rebooting",
    "validating",
    "stage_complete",
    "finishing",
    "completed",
    "refused",
    "paused_needs_attention",
    "failed_after_mutation",
)
# Phases after which the host may have changed: the journal can no longer be discarded.
MUTATED = ("prereq_updating", "prereq_rebooting", "upgrading", "rebooting", "validating", "stage_complete", "finishing")
TEXT_FIELDS = ("phase", "stage", "reason", "pinned_tag", "image_store", "data_root", "engine", "observed_os")
JSON_FIELDS = (
    "disks",
    "recovery_points",
    "prior_services",
    "image_ids",
    "stage_results",
    "held_packages",
    "evidence",
    "host_evidence",
)
OPERATION = re.compile(r"[A-Za-z0-9-]{1,64}")
TEXT = re.compile(r"[A-Za-z0-9 ._:/+@=-]{0,200}")
VERSION = re.compile(r"[0-9]{2}\.[0-9]{2}")


class Refused(Exception):
    pass


def _path(state_dir: str) -> str:
    return os.path.join(state_dir, JOURNAL)


def load(state_dir: str) -> dict | None:
    try:
        with open(_path(state_dir), encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise Refused("the journal is unreadable") from exc
    if not isinstance(data, dict):
        raise Refused("the journal is unreadable")
    return data


def _write(state_dir: str, data: dict) -> None:
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    data["updated_at"] = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".os-upgrade.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, _path(state_dir))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _owned(state_dir: str, operation: str) -> dict:
    data = load(state_dir)
    if data is None:
        raise Refused("no maintenance journal is open")
    if data.get("operation_id") != operation:
        raise Refused("the journal belongs to another operation")
    return data


def begin(state_dir: str, operation: str, kind: str, target: str, stages: str) -> None:
    if not OPERATION.fullmatch(operation) or kind not in KINDS or not VERSION.fullmatch(target):
        raise Refused("invalid operation, kind or target")
    stage_list = [s for s in stages.split(",") if s]
    if not stage_list or not all(VERSION.fullmatch(s) for s in stage_list):
        raise Refused("invalid stages")
    existing = load(state_dir)
    if existing is not None and existing.get("phase") != "completed":
        if existing.get("operation_id") == operation:
            return  # idempotent retry
        raise Refused("another maintenance operation is open")
    _write(
        state_dir,
        {
            "schema": 1,
            "operation_id": operation,
            "kind": kind,
            "target": target,
            "stages": stage_list,
            "stage": stage_list[0],
            "phase": "requested",
            "sequence": 0,
            "started_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        },
    )


def set_field(state_dir: str, operation: str, field: str, value: str) -> None:
    data = _owned(state_dir, operation)
    if field not in TEXT_FIELDS or not TEXT.fullmatch(value):
        raise Refused("invalid field or value")
    if field == "phase":
        if value not in PHASES:
            raise Refused("unknown phase")
        data["sequence"] = int(data.get("sequence", 0)) + 1
        if value in MUTATED:
            data["mutated"] = True
    data[field] = value
    _write(state_dir, data)


def record(state_dir: str, operation: str, field: str, raw: str) -> None:
    data = _owned(state_dir, operation)
    if field not in JSON_FIELDS:
        raise Refused("invalid field")
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise Refused("invalid JSON") from exc
    data[field] = value
    _write(state_dir, data)


def close(state_dir: str, operation: str) -> None:
    set_field(state_dir, operation, "phase", "completed")


def discard(state_dir: str, operation: str) -> None:
    data = _owned(state_dir, operation)
    if data.get("mutated"):
        raise Refused("the host may have changed; the journal is kept for recovery")
    os.unlink(_path(state_dir))


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    command, state_dir, rest = argv[0], argv[1], argv[2:]
    try:
        if command == "begin" and len(rest) == 4:
            begin(state_dir, *rest)
        elif command == "get" and not rest:
            data = load(state_dir)
            if data is None:
                return 1
            print(json.dumps(data, sort_keys=True))
        elif command == "set" and len(rest) == 3:
            set_field(state_dir, *rest)
        elif command == "record" and len(rest) == 3:
            record(state_dir, *rest)
        elif command == "close" and len(rest) == 1:
            close(state_dir, rest[0])
        elif command == "discard" and len(rest) == 1:
            discard(state_dir, rest[0])
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except Refused as reason:
        print(f"Refused: {reason}.", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
